"use strict";

const $ = id => document.getElementById(id);
const demo = !$("demo").hidden;
const labels = {applied: "Applied", later: "Later", skip: "Skipped"};
const paths = {
  check: "m5 12.5 4.5 4.5L19 7.5", alert: "M12 8v5M12 16.5v.1M12 3 2.5 20h19z",
  out: "M9 5H5v14h14v-4M14 4h6v6M20 4 11 13", mail: "M3 6h18v13H3zM3 7l9 6.5L21 7",
  x: "M4 4l16 16M20 4 4 20", link: "M4 4h16v16H4zM8 11v5M8 8v.1M12 16v-5M12 13c.5-2.5 4-2.5 4 .5V16"
};
let listing, busy = false, timer, currentJob, currentContact;
const trackingPage = location.pathname !== "/";
const wide = globalThis.matchMedia?.("(min-width: 1700px)");
const trackingRequest = payload => site.request(payload, undefined, "tracker");
const readable = value => value ? value.charAt(0).toUpperCase() + value.slice(1) : "";
const statusName = value => ({replied: "Got a reply", "recruiter screen": "Recruiter screen",
  "follow-up sent": "Followed up", contacted: "Messaged", reopened: "Reopened"})[value] || readable(value);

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
  if (demo) return button(label, preview, cls || "preview");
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
  const year = (listing?.today || listing?.day)?.slice(0, 4);
  return new Date(day + "T12:00:00Z").toLocaleDateString("en-US",
    {month: "long", day: "numeric", year: year && !day.startsWith(year) ? "numeric" : undefined, weekday: weekday ? "long" : undefined, timeZone: "UTC"});
}

function stampDate(stamp, zone) {
  const value = new Date(stamp * 1000);
  const year = value.toLocaleDateString("en-US", {year: "numeric", timeZone: zone});
  const current = (listing?.today || listing?.day)?.slice(0, 4);
  return value.toLocaleDateString("en-US", {month: "long", day: "numeric", timeZone: zone,
    year: year === current ? undefined : "numeric"});
}

function reloadPage() {
  return trackingPage ? loadTracking() : refresh({reopen: currentJob});
}

async function run(task) {
  if (busy) return;
  busy = true;
  try {
    await task();
  } catch (error) {
    site.failed();
    if (site.unlocked && /changed|later change|already decided/i.test(error.message)) {
      $("dialog").close();
      toast(error.message);
      await reloadPage().catch(site.failed);
    } else if ($("dialog").open) $("problem").textContent = error.message;
    else if (site.unlocked) toast(error.message, button("Refresh", () => run(reloadPage)));
  } finally {
    busy = false;
  }
}
function openChoices(picks) {
  return picks.filter(j => !j.decision).filter(j => !j.closed);
}
// Match the same action within the same job, even after rows change order.
// A job opener has its own identity because its date, scores and title can change.
const focusScopes = new WeakMap();
function focusScope(node, ...identity) {
  focusScopes.set(node, identity);
  return node;
}
function focusKey(control) {
  for (let node = control; node; node = node.parentElement) {
    const scope = focusScopes.get(node);
    if (scope) {
      const action = node === control ? null : control.getAttribute("aria-label") || control.textContent;
      return JSON.stringify([...scope, action]);
    }
  }
}
// Take the snapshot after the last await. A reader can scroll during a request.
function preserveView(update) {
  const y = window.scrollY, lane = $("lane").scrollTop;
  const rail = document.querySelector(".rail")?.scrollTop;
  const focused = document.activeElement, key = focusKey(focused);
  const result = update();
  if (focused && !focused.isConnected) {
    const controls = document.querySelectorAll("#workspace :is(button,a,summary,[tabindex])");
    const target = key && Array.from(controls).find(control => focusKey(control) === key);
    (target || $("lane")).focus({preventScroll: true});
    // In the narrow Today grid the lane uses display: contents.
    if (document.activeElement === document.body) $("picks")?.focus({preventScroll: true});
  }
  $("lane").scrollTop = lane;
  const next = document.querySelector(".rail");
  if (next && rail) next.scrollTop = rail;
  window.scrollTo(0, y);
  return result;
}
async function refresh({reopen, decided, idle = false} = {}) {
  const fresh = await site.request({action: "list"});
  if (idle && !site.idle()) return;
  const {picks, earlier, previous, day} = fresh;
  const remaining = openChoices(picks);
  // A posting may have closed while the previous card was open.
  const nextEarlier = decided && (decided.reopened || decided.day !== day) && openChoices(earlier)[0];
  const selected = (reopen && [...picks, ...earlier, previous].find(j => j?.id === reopen)) || nextEarlier || remaining[0]
    || picks.find(j => j.id === decided?.id) || picks.find(j => !j.closed)
    || (wide?.matches && earlier[0]);
  if (idle) {
    const job = selected && await site.request({action: "detail", id: selected.id});
    if (site.idle()) preserveView(() => {
      showList(fresh, remaining.length);
      showJob(job, currentContact);
    });
    return;
  }
  showList(fresh, remaining.length);
  if (selected) await openJob(selected.id);
  else showJob(null);
}
function showList(fresh, count) {
  listing = fresh;
  const {picks, earlier, previous, day, due} = listing;
  $("headline").textContent = count ? count + (count === 1 ? " job" : " jobs") + " to decide on"
    : !picks.length && listing.scoringFailure ? listing.scoringFailure
    : earlier.length ? "No new jobs today." : "New jobs arrive at 7:00 AM.";
  $("date").textContent = localDate(day, true) + (picks.length && listing.scoringFailure ? " · " + listing.scoringFailure : "");
  $("backup").textContent = listing.backupNote || "";
  $("backup").hidden = !listing.backupNote;
  $("left").textContent = count || "";
  $("due").hidden = $("notice").hidden = !due;
  $("due").textContent = due || "";
  $("needs").textContent = due + (due === 1 ? " application needs" : " applications need") + " you";
  $("picks").replaceChildren(...picks.map(pickCard));
  $("earlier").hidden = !earlier.length;
  $("rows").replaceChildren(...earlier.map(earlierRow));
  $("previous").hidden = !previous;
  $("previous").replaceChildren();
  if (previous) $("previous").append(focusScope(button(
    "Last decision: " + labels[previous.decision] + ", " + previous.title + " at " + previous.company,
    () => selectPick(previous.id)), "pick", previous.id));
}
function scores(job) {
  if (!job.work || !job.fit) return null;
  return el("span", "scores", "Work ", el("b", "", job.work), " Fit ", el("b", "", job.fit));
}
function secondLook(job) {
  return job.secondLook && el("span", "close small", "Second look · First shown " + localDate(job.secondLook));
}
function pickCard(job) {
  const status = labels[job.decision] || (job.closed ? "Closed" : "");
  const card = button(el("span", "muted small", job.company), () => selectPick(job.id), "pick");
  card.append(el("strong", "", job.title));
  if (job.secondLook) card.append(secondLook(job));
  if (job.close) card.append(el("span", "close small", job.stretch ? "Stretch" : "Close match"));
  if (job.location) card.append(el("span", "muted small", job.location));
  card.append(el("span", "pay small" + (job.pay === "Pay not listed" ? " muted" : ""), job.pay),
    el("span", "row muted small", el("span", "", job.age.replace(/^Posted /, "")),
      status ? el("span", "done", status) : scores(job)));
  return focusScope(card, "pick", job.id);
}
function earlierRow(job) {
  const yesterday = Date.parse(listing.day) - Date.parse(job.day) === 86400000;
  const note = (job.stretch ? "Stretch " : job.close ? "Close match " : "Picked ") + (yesterday ? "yesterday" : localDate(job.day))
    + (job.decision === "later" ? ". You chose Later." : job.unconfirmed ? ". Opening unconfirmed." : ". Posting still open.");
  const row = button(el("span", "", el("strong", "", job.title), el("span", "company small muted", job.company)),
    () => selectPick(job.id), "line earlier-job");
  if (job.location) row.children[0].append(el("span", "small muted", job.location));
  if (job.secondLook) {
    if (job.location) row.children[0].append(el("br"));
    row.children[0].append(secondLook(job));
  }
  row.append(el("span", "small muted", note), el("span", "open-label small", "Open"));
  return focusScope(row, "pick", job.id);
}
function selectPick(id) {
  return run(async () => {
    await openJob(id);
    if (wide?.matches ? $("detail").getBoundingClientRect().top < 0 : !listing.picks.some(j => j.id === id)) {
      $("detail").scrollIntoView({block: "start"});
    }
  });
}
function requirement(item, match = false) {
  return el("span", "", item.line,
    item.note && el("span", "excerpt muted small", item.note),
    item.excerpt && el("span", "excerpt muted small",
      match ? "Your resume: " : "Closest on your resume: ", item.excerpt));
}
function reasons(title, lines, gap, quotes = false) {
  if (!lines.length) return null;
  return el("div", gap ? "gap" : "", el("h3", "", title),
    el("ul", "", lines.map(item => el("li", "", quotes ? el("span", "muted", "•") : icon(gap ? "alert" : "check"),
      requirement(item, !gap)))));
}
function unfinishedChecks(lines) {
  const label = lines.length === 1 ? "1 requirement wasn't fully checked" :
    lines.length + " requirements weren't fully checked";
  return el("details", "unfinished", el("summary", "", label),
    el("ul", "", lines.map(item => el("li", "", requirement(item)))));
}
function jobHistory(job) {
  if (!job.history?.length) return null;
  return el("details", "history small", el("summary", "", "Application history"),
    ...job.history.map(event => el("p", "", stampDate(event.stamp, job.zone) + ": " +
      (event.label || statusName(event.state)))));
}
// City and state, optionally with a street, ZIP and country. A short line
// alone isn't enough evidence to discard another value after Locations.
const placeLine = /^(?:\d{1,6}\s+[^,]{1,60},\s*)?\p{Lu}[\p{L} .’'-]{1,45},\s*[A-Z]{2}(?:,?\s+\d{5}(?:-\d{4})?)?(?:,\s*(?:US|USA|United States(?: of America)?))?$/u;

// Some boards append a table as individual lines. The section splitter can
// recognize a label as a heading, so check the whole suffix in reading order.
function footerStart(lines) {
  const label = /^(?:job (?:category|schedule|function|type|family|shift)|business unit|posting date|apply before|locations?|full time or part time|workplace type):?$/i;
  const info = /^job info(?:rmation)?:?$/i;
  const id = /^(?:job (?:identification|id)|requisition (?:id|number)):?$/i;
  const start = lines.findLastIndex((line, i) => info.test(line) || (id.test(line) && !info.test(lines[i - 1])));
  if (start < 0) return lines.length;
  let labels = 0;
  let i = info.test(lines[start]) ? start + 1 : start;
  while (i < lines.length) {
    const key = lines[i++], value = lines[i++];
    if (id.test(key)) {
      if (!value || value.length > 40 || !/^[\w-]+$/.test(value) || !/\d/.test(value)) return lines.length;
    } else if (/^locations?:?$/i.test(key)) {
      if (!placeLine.test(value)) return lines.length;
      while (i < lines.length && placeLine.test(lines[i])) i++;
    } else {
      if (!label.test(key)) return lines.length;
      if (value && (value.length > 72 || /[.!?]$/.test(value) || label.test(value) || id.test(value))) return lines.length;
    }
    labels++;
  }
  return labels >= 2 ? start : lines.length;
}
function joinPlaces(lines) {
  const place = /^[A-Z][\p{L} .’'-]{1,40}, [A-Z]{2}$/u;
  const result = [];
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i], start = line.lastIndexOf("(");
    if (start >= 0 && place.test(line.slice(start + 1))) {
      let end = i + 1;
      while (end < lines.length && place.test(lines[end])) end++;
      const last = lines[end];
      if (last?.endsWith(")") && place.test(last.slice(0, -1))) {
        result.push(lines.slice(i, end + 1).join(", "));
        i = end;
        continue;
      }
    }
    result.push(line);
  }
  return result;
}
function displaySections(sections) {
  const clean = line => line.replace(/(?<=:)\s+\*\*(?!\S)|(?<!\w)\*\*(?=\S)|(?<=\S)\*\*(?!\w)/g, "");
  sections = sections.map(s => ({...s, heading: clean(s.heading), lines: s.lines.map(clean)}));
  let left = footerStart(sections.flatMap(s => s.heading ? [s.heading, ...s.lines] : s.lines));
  const result = [];
  for (const section of sections) {
    if (!left) break;
    if (section.heading) left--;
    const lines = section.lines.slice(0, left);
    left -= lines.length;
    if (lines.length || !section.lines.length) result.push({...section, lines: joinPlaces(lines)});
  }
  return result;
}
const sentences = new Intl.Segmenter("en", {granularity: "sentence"});
const proseHeading = /^(?:locations?|addresses|compensation|salary|pay range|legal|disclaimers?|eeo|equal (?:employment )?opportunity|privacy)\b/i;
const legalText = /\b(?:eeo|equal (?:employment )?opportunity|affirmative action|reasonable accommodations?|protected (?:class|status|characteristic)s?|without regard to|discriminat(?:e|ion)|applicable laws?|qualified applicants|privacy (?:policy|notice))\b/i;
const payText = /[$£€]\s*\d|\b(?:USD|salary range|pay range|base pay|base salary)\b|\d{2,3}(?:,\d{3}|k)\s*(?:to|[-–—])\s*\d/i;
function paragraphOnly(line) {
  return line.endsWith(":") || legalText.test(line) || payText.test(line) || placeLine.test(line)
    || /^\d+\s+[\p{L}\d .’'-]+ (?:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|lane|ln)\b/iu.test(line)
    || /^\(.+, [A-Z]{2}\)$/.test(line);
}
function descriptionSection({heading, lines}) {
  const section = el("section", "", heading && el("h3", "", heading));
  // Judge the section as a whole. Keep an occasional longer duty in its
  // list, but never fold an introduction, pay range or address into it.
  const candidates = lines.filter(line => !paragraphOnly(line));
  const brief = line => line.length <= 240 && Array.from(sentences.segment(line)).length === 1;
  const list = lines.length >= 3 && !proseHeading.test(heading) && candidates.length >= 2
    && candidates.filter(brief).length > candidates.length / 2;
  let bullets;
  for (const line of lines) {
    if (list && !paragraphOnly(line)) {
      if (!bullets) {
        bullets = el("ul");
        section.append(bullets);
      }
      bullets.append(el("li", "", line));
    } else {
      bullets = null;
      section.append(el("p", "", line));
    }
  }
  return section;
}
function article(job) {
  const text = el("article", "panel read", el("p", "muted", job.company), el("h2", "", job.title),
    el("div", "facts", ...[job.location, job.pay, job.age].filter(Boolean).map(v => el("span", "", v)),
      scores(job), secondLook(job), job.scorer && el("span", "muted small", "Scored by " + job.scorer), job.close && el("span", "close", job.stretch ? "Stretch" : "Close match")));
  if (job.credential) text.append(el("p", "small", job.credential));
  if (job.notesPending) text.append(el("p", "muted small", "Notes aren't ready yet."));
  if (job.history?.length) text.append(jobHistory(job));
  if (job.why.length || job.gaps.length) {
    text.append(el("section", "why", reasons(job.rules ? "Main requirements" : "What matches", job.why, false, job.rules),
      reasons(job.rules || job.unconfirmed ? "Check first" : "Worth checking", job.gaps, true)));
  }
  if (job.unfinished?.length) text.append(unfinishedChecks(job.unfinished));
  const description = el("div", "description");
  description.append(...displaySections(job.sections).map(descriptionSection));
  text.append(description);
  return text;
}
function detailView(job, person, actions) {
  const rail = focusScope(el("aside", "rail", actions), "rail", job.ref);
  rail.tabIndex = 0;
  rail.setAttribute("aria-label", "Job actions");
  currentContact = undefined;
  if (job.id && !job.undoOnly && ((!job.final && job.decision !== "skip") || job.people.length)) {
    const index = Math.max(0, job.people.findIndex(p => p.id === person));
    rail.append(contact(job, index));
  }
  const body = job.id ? article(job) : el("article", "panel read", external(job.url, job.url), jobHistory(job));
  return focusScope(el("div", "detail", body, rail), "detail", job.ref);
}
async function openJob(id, person) {
  const job = await site.request({action: "detail", id});
  showJob(job, person);
}
function showJob(job, person) {
  currentJob = job?.id ?? null;
  for (const [id, rows] of [["picks", listing.picks], ["rows", listing.earlier]]) {
    rows.forEach((row, i) => $(id).children[i].setAttribute("aria-pressed", String(row.id === currentJob)));
  }
  if (listing.previous) $("previous").children[0].setAttribute("aria-pressed", String(listing.previous.id === currentJob));
  if (job) $("detail").replaceChildren(detailView(job, person, decisions(job)));
  else {
    const message = listing.empty.split("\n").slice(1).join("\n");
    $("detail").replaceChildren();
    if (message) $("detail").append(el("p", "panel empty", message));
  }
  fitRail();
}

// Until the rail sticks, the heading, notice or cards take up part of the
// viewport. On full-width rows keep the picker in the gutter until page end.
function fitRail() {
  if (!site.unlocked) return;
  const rail = document.querySelector(".rail");
  const bounds = rail?.parentElement.getBoundingClientRect();
  if (rail) rail.style.setProperty("--inset", Math.ceil(Math.max(20, bounds.top)) + "px");
  const besideJob = bounds && bounds.top < innerHeight - 200 && bounds.bottom >= innerHeight
    && getComputedStyle(rail).position === "sticky";
  const atEnd = Math.ceil(window.scrollY) + innerHeight >= document.documentElement.scrollHeight;
  $("colors").classList.toggle("compact", !atEnd && !besideJob && !(wide.matches && document.querySelector(".board")));
}
if (site.unlocked) {
  window.addEventListener("scroll", fitRail, {passive: true});
  window.addEventListener("resize", fitRail);
  new ResizeObserver(fitRail).observe($("workspace"));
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
    const result = await site.request({action, id: job.id, jobVersion: job.version, receipt, ...extra});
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
function chooseChannel(save) {
  modal("How did you reach out?", ["LinkedIn", "Email", "X"].map(label =>
    button(label, () => save(label === "Email" ? "email" : label))));
}
function saveContact(job, person, action, data) {
  const receipt = crypto.randomUUID();
  if (trackingPage) return changeTracking({action, ref: job.ref, version: job.version, contact: person?.id,
    contactVersion: person?.version, receipt, ...data}, person?.id);
  run(async () => {
    const result = await site.request({action, id: job.id, contact: person?.id, version: person?.version,
      jobVersion: job.version, receipt, ...data});
    $("dialog").close();
    await openJob(job.id, person?.id);
    const badge = await trackingRequest({action: "badge"});
    site.badge(badge.due);
    if ($("notice").hidden !== !badge.due || badge.due !== listing.due) await refresh({reopen: job.id});
    toast(result.notice, result.contactUndo && undoTracking(result.contactUndo));
  });
}
function undoTracking(receipt) {
  return button("Undo", () => run(async () => {
    const data = await trackingRequest({action: "undo", receipt});
    await reloadPage();
    toast(data.notice);
  }));
}
function findContact(job) {
  if (!job.method) return null;
  const payload = {action: "research", ref: job.ref, version: job.version};
  return button("Find a contact", () => {
    if (trackingPage) return changeTracking(payload);
    run(async () => {
      const data = await trackingRequest(payload);
      await refresh({reopen: job.id});
      toast(data.notice);
    });
  }, "quiet small");
}
function corrections(person, job) {
  const menu = el("select", "quiet small");
  menu.setAttribute("aria-label", "Give feedback");
  menu.add(new Option("Give feedback", ""));
  for (const key of job.feedback) menu.add(new Option(readable(key), key));
  menu.onchange = () => {
    const value = menu.value;
    menu.value = "";
    if (value) updatePerson(job, person, value);
  };
  return menu;
}
function updatePerson(job, person, value) {
  const payload = {action: "outreach", id: person.id, version: person.version, jobVersion: job.version,
    value, receipt: crypto.randomUUID()};
  if (trackingPage) return changeTracking(payload, person.id);
  run(async () => {
    const result = await trackingRequest(payload);
    await refresh({reopen: job.id});
    toast(result.notice, result.undo?.receipt === payload.receipt && undoTracking(payload.receipt));
  });
}
function canEdit(job) {
  return !job.final && job.decision !== "skip";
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
  if (!canEdit(job)) return el("li", "", icon(address ? "mail" : "x"), main, end);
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
  currentContact = person?.id;
  const add = () => modal("Add someone", [field("Name", "name", "", true), field("Role (optional)", "role"),
    field("LinkedIn URL (optional)", "profile"), field("Email (optional)", "email"),
    field("X handle or profile URL (optional)", "x")], data => saveContact(job, null, "add", data));
  if (!person) {
    const url = "https://www.linkedin.com/search/results/people/?keywords=" +
      encodeURIComponent(job.company + " " + job.team);
    return el("div", "panel", el("h3", "", "Contact"),
      el("p", "muted small absent", "No confirmed person for this team yet."),
      el("div", "stack", profile(url, "Search LinkedIn", "search"), button("Add someone", add), findContact(job)));
  }
  const initials = person.name.split(/\s+/).map(s => s.match(/\p{L}/u)?.[0]).filter(Boolean).slice(0, 2).join("");
  const choose = () => chooseChannel(channel => saveContact(job, person, "contacted", {channel}));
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
      el("p", "small muted", [person.role, job.company].filter(Boolean).join(", ")))),
    el("p", "small about", person.note),
    person.angle && el("p", "small", person.angle),
    person.shared.length > 0 && el("p", "small", "Shared background: " + person.shared.join(", ")),
    links, person.evidence?.length > 0 && el("details", "history small",
      el("summary", "", "Evidence"), ...person.evidence.map(item => el("p", "", item.excerpt || item.kind,
        " ", item.url && profile(item.url, "Source")))),
    person.history?.length > 0 && el("details", "history small", el("summary", "", "Contact history"),
      person.history.map(e => el("p", "", stampDate(e.stamp, job.zone) + ": " + statusName(e.action)))),
    el("div", "stack",
      canEdit(job) ? el("div", "two", person.available ? button("I reached out", choose) : el("span", "done", "Reached out"),
        button("Someone else", next)) :
        job.people.length > 1 && button("Someone else", () => panel.replaceWith(contact(job, (index+1) % job.people.length))),
      button("Find on Apollo", () => apollo(person.name, job.company), "quiet small"),
      canEdit(job) && findContact(job),
      canEdit(job) && person.state === "suggested" && button("Reviewed", () => updatePerson(job, person, "reviewed"), "quiet small"),
      canEdit(job) && corrections(person, job)));
  return focusScope(panel, "contact", job.ref, person.id);
}

if (site.unlocked && !trackingPage) {
  run(() => refresh());
  setInterval(() => {
    if (site.unlocked && site.idle()) run(() => refresh({reopen: currentJob, idle: true}));
  }, 60000);
}
