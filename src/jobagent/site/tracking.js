"use strict";

// Today supplies the detail view, contact controls, clipboard fallback and safe DOM helpers.
const view = location.pathname.slice(1);
const titles = {applied: "Applied", people: "People", archive: "Archive", outcomes: "Outcomes"};
const searchable = view === "applied" || view === "archive";
const split = () => searchable && wide?.matches;
let openRef = searchable ? new URLSearchParams(location.search).get("job") : null;
let offset = 0, jobs = new Map(), detail = null, openings = [];
let pendingOpening;

const note = text => el("p", "muted small", text);
const actions = (...items) => el("div", "act", ...items);
const dayOf = stamp => stampDate(stamp, listing.zone);
const heading = (text, count) => el("div", "group-title", el("h3", "", text),
  count == null ? null : el("span", "muted small", count));
const stageAction = (job, value) => changeTracking({action: "stage", ref: job.ref, version: job.version, value});
const reply = job => button("Got a reply", () => stageAction(job, "replied"));
function menu(label, values, perform, cls) {
  const select = el("select", cls);
  select.setAttribute("aria-label", label);
  select.add(new Option(label, ""));
  for (const value of values) select.add(new Option(statusName(value), value));
  select.onchange = () => {
    const value = select.value;
    select.value = "";
    if (value) perform(value);
  };
  return select;
}
function stages(job) {
  const choices = listing.stages.slice(2).filter(value => {
    if (value === "replied" && (job.talking || job.void)) return false;
    return value !== job.state || job.canRepeat;
  });
  return menu("Update status", choices, value => stageAction(job, value));
}
function archiveActions(job) {
  const reopen = button("Reopen", () => changeTracking({action: "reopen", ref: job.ref, version: job.version}));
  return job.applied && job.state !== "accepted" ? [reply(job), reopen] : [reopen];
}
function undoChange(receipt) {
  return button("Undo", () => changeTracking({action: "undo", receipt}));
}
function email(person) {
  if (!person?.email) return null;
  const address = site.emailAddress(person.email);
  return el("div", "email", address, button("Copy email", () => copyAddress(person.email, address)));
}
function linkedIn(person) {
  return person?.profile && profile(person.profile, "Open LinkedIn");
}
function matching(job) {
  const query = $("search").value.trim().toLowerCase();
  return !query || [job.company, job.title, ...job.people.map(p => p.name)].join(" ").toLowerCase().includes(query);
}
function jobButton(job, person) {
  const b = button(job.title, () => run(() => selectOpening(item)), "opening");
  const item = {job, person, button: b};
  openings.push(item);
  return focusScope(b, "opening", job.ref, person);
}
function trackedActions(job) {
  const controls = el("div", "panel stack");
  if (detail.apply) controls.append(job.applied ? profile(detail.apply.url, "Open posting", "posting") :
    profile(detail.apply.url, detail.apply.label, "apply primary"));
  if (detail.closed) controls.append(note("This posting is closed."));
  if (job.group === "archive") {
    controls.append(...archiveActions(job));
  } else if (job.applied) {
    if (job.talking || job.void) controls.append(reply(job));
    controls.append(stages(job));
  } else {
    if (job.state !== "interested") controls.append(button("Interested", () => stageAction(job, "interested")));
    if (job.shown) controls.append(button("I applied", () => stageAction(job, "applied")));
    controls.append(externalPage("Open Today", "/"));
  }
  return controls;
}
function externalPage(label, url) {
  const link = el("a", "", label);
  link.href = url;
  return link;
}
function expanded(job, person = detail.person) {
  const box = el("section", "opened", button("Close details", closeDetail, "quiet small"),
    detailView(detail, person, trackedActions(job)));
  box.id = "open-job";
  return focusScope(box, "opened", job.ref);
}
function group(title, rows, empty) {
  return el("section", "group", heading(title, rows.length), el("div", "panel",
    rows.length ? rows : el("p", "empty", empty)));
}

function reminder(job) {
  const item = job.next;
  if (item.kind === "person") {
    const p = job.people.find(c => c.id === item.id);
    const sent = p.history.find(e => e.action === "contacted");
    return ["Follow up with " + (p.name || "your contact"),
      sent ? "You messaged them on " + dayOf(sent.stamp) + ". No reply yet." : "No reply yet.",
      actions(linkedIn(p), button("I followed up", () => updatePerson(job, p, "follow-up sent")),
        button("They replied", () => updatePerson(job, p, "replied")),
        button("Snooze", () => updatePerson(job, p, "snooze"), "quiet"), job.void && reply(job)), email(p)];
  }
  const p = job.people.find(c => c.available);
  const snooze = button("Snooze", () => changeTracking({action: "snooze", ref: job.ref, version: job.version}));
  if (!p) return ["Reach out", "Nobody contacted yet.", actions(profile(job.url, "Open posting"), snooze)];
  return ["Reach out to " + p.name, "Nobody contacted yet. " + (p.note || p.role || ""),
    actions(!p.email && linkedIn(p), button("I reached out", () => chooseChannel(channel =>
      changeTracking({action: "outreach", id: p.id, version: p.version, jobVersion: job.version,
        value: "contacted", channel}))), snooze), email(p)];
}
function applicationRow(job) {
  const last = job.history.at(-1);
  const message = job.people.find(p => p.history.some(e => e.action === "contacted" && e.stamp === job.sent));
  let title, description, controls, address;
  if (job.group === "due") {
    [title, description, controls, address] = reminder(job);
    if (job.applied) controls.append(stages(job));
  } else if (job.group === "void") {
    title = "Quiet since " + localDate(job.quietSince) + ".";
    description = job.rejectOn ? "Moves to Rejected on " + localDate(job.rejectOn) + "." : "No automatic rejection.";
    controls = actions(reply(job), button("Rejected", () => stageAction(job, "rejected")), stages(job));
  } else if (job.group === "talking") {
    title = ["interview", "offer", "recruiter screen"].includes(job.state) ? statusName(job.state) : "In conversation";
    description = "Last update " + dayOf(job.news || last.stamp);
    controls = actions(reply(job), stages(job));
  } else {
    title = job.next ? "Follow-up on " + localDate(job.next.date) : "Waiting for news";
    description = job.sent ? "You messaged " + (message?.name || "them") + " on " + dayOf(job.sent) : "Nobody contacted yet";
    controls = actions(stages(job));
  }
  const entry = el("div", "entry", el("div", "line",
    el("div", "", jobButton(job), note(job.company + (job.applied ? ". Applied " + localDate(job.applied) : ""))),
    el("div", "", el("p", job.group === "due" ? "ask" : "", title), note(description), address), controls));
  return focusScope(entry, "entry", job.ref);
}
function appliedPage() {
  const rows = [...jobs.values()].filter(j => j.group !== "archive" && (j.applied || j.group === "due"));
  const count = rows.filter(j => j.applied).length;
  $("subheading").textContent = count + (count === 1 ? " open application" : " open applications");
  if ($("search").value && !rows.some(matching)) return [el("p", "panel empty", "No matching applications.")];
  if (!rows.length) return [el("p", "panel empty", "Open applications and follow-ups will appear here.")];
  return [
    ["Needs you", "due", "Nothing needs you right now."],
    ["In conversation", "talking", "Replies and interviews show up here."],
    ["Fresh", "fresh", "New applications wait here until their follow-up date."],
    ["The void", "void", "Applications go here when the company goes quiet."]
  ].map(([name, key, hint]) => {
    const show = rows.filter(j => j.group === key && matching(j));
    if (key === "void") show.sort((a,b) => b.quietSince.localeCompare(a.quietSince));
    if (key === "due") show.sort((a,b) => a.next.kind.localeCompare(b.next.kind) || a.next.due - b.next.due);
    return group(name, show.map(applicationRow), $("search").value ? "No matching applications." : hint);
  });
}
function personUpdate(job, p) {
  if (job.final || job.skipped || ["declined","closed"].includes(p.state)) return null;
  const options = ["replied", "positive reply", "conversation scheduled", "referred", "declined", "closed"];
  if (p.state === "contacted") {
    options.push("follow-up sent");
    if (p.dueNow) options.push("snooze");
    if (p.due) options.push("dismiss reminder");
  }
  return menu("Update", options.filter(value => value !== p.state),
    value => updatePerson(job, p, value));
}
function personRow(links) {
  const lastEvent = p => p.history.filter(e => !["snooze", "reviewed", "dismiss reminder"].includes(e.action)).at(-1);
  links.sort((a,b) => (lastEvent(b)?.stamp || 0) - (lastEvent(a)?.stamp || 0));
  const p = links.find(p => p.name) || links[0], latest = links[0], event = lastEvent(latest);
  const job = jobs.get(String(p.job_id));
  const pending = links.find(c => c.due);
  const next = pending ? (pending.dueNow ? "Follow up today" : "Follow up " + dayOf(pending.due)) :
    links.some(c => jobs.get(String(c.job_id)).group === "talking") ? "In conversation" :
    links.every(c => jobs.get(String(c.job_id)).final) ? "Application finished" :
    ["declined", "closed"].includes(latest.state) ? statusName(latest.state) :
    links.some(c => jobs.get(String(c.job_id)).void) ? "In the void" : "Waiting for news";
  const sent = {email: "You emailed", LinkedIn: "You messaged on LinkedIn", X: "You messaged on X"};
  const description = event ? (event.action === "contacted" ? sent[latest.channel] || "You messaged" :
    statusName(event.action)) + ", " + dayOf(event.stamp) : "";
  const roles = links.map(person => {
    const opening = jobs.get(String(person.job_id));
    return el("div", "role", jobButton(opening, person.id), links.length > 1 && note(opening.company),
      personUpdate(opening, person), corrections(person, {...opening, feedback: listing.feedback}));
  });
  const entry = el("div", "entry", el("div", "line people",
    el("div", "", el("strong", "", p.name || "Former contact"), note([p.role, job.company].filter(Boolean).join(", "))),
    el("div", "", roles), el("div", "", el("p", pending?.dueNow ? "ask" : "", next), note(description)),
    actions(linkedIn(p), email(p), p.x && profile("https://x.com/" + p.x, "X"))));
  return focusScope(entry, "person", job.ref, p.id);
}
function peoplePage() {
  $("subheading").textContent = "Everyone you've contacted, or who wrote to you first";
  const byPerson = new Map();
  for (const p of listing.contacts) {
    if (!p.history.some(e => !["reviewed", "snooze", "dismiss reminder"].includes(e.action))) continue;
    if (!byPerson.has(p.person)) byPerson.set(p.person, []);
    byPerson.get(p.person).push(p);
  }
  return [group("Your contacts", [...byPerson.values()].map(personRow), "People you contact will appear here.")];
}
function archivePage() {
  $("subheading").textContent = "Finished and skipped jobs. Reopen one if something changes.";
  const all = [...jobs.values()].filter(j => j.group === "archive" && matching(j)).sort((a,b) => b.ended - a.ended);
  const selected = all.findIndex(j => j.ref === openRef);
  if (selected >= 0) offset = Math.floor(selected / 50) * 50;
  if (offset >= all.length) offset = Math.max(0, Math.floor((all.length-1)/50)*50);
  const rows = all.slice(offset, offset + 50).map(job => {
    const result = job.skipped ? ["Skipped", job.reason].filter(Boolean).join(", ") :
      job.history.at(-1).label || statusName(job.state);
    const entry = el("div", "entry", el("div", "line",
      el("div", "", jobButton(job), note(job.company)), el("div", "", el("p", "", result), note(dayOf(job.ended))),
      actions(...archiveActions(job))));
    return focusScope(entry, "entry", job.ref);
  });
  const page = by => run(async () => {
    offset += by;
    openRef = null;
    await render();
    $("lane").scrollTop = 0;
    window.scrollTo(0, 0);
  });
  return [el("section", "panel", rows.length ? rows : el("p", "empty", $("search").value ?
    "No matching entries." : "Finished and skipped jobs will appear here.")),
    all.length > 50 && focusScope(actions(offset > 0 && button("Previous", () => page(-50)),
      el("span", "small", (offset+1) + "–" + Math.min(offset+50, all.length) + " of " + all.length),
      offset+50 < all.length && button("Next", () => page(50))), "pagination")];
}
const captions = {
  "Shown by tier": "Match type", "Shown by family": "Kind of work", "Shown by source": "Posting source",
  "Shown by work": "Work alignment", "Shown by fit": "Resume fit", "Shown by age": "Posting age",
  "Affiliation": "Shared background", "Outreach age": "Time since outreach", "Review": "Contacts to review",
  "Shown": "Jobs shown", "Contacted": "People contacted", "Response hours, median": "Median hours to reply",
  "Age-eligible linked applications": "Recent postings when you applied",
  main: "Pick", stretch: "Close match", external: "Pasted link", unknown: "Unknown", da: "Data analysis",
  ds: "Data science", biz: "Business and finance", mle: "Machine learning", demo: "Demo", email: "Email",
  "positive reply": "Positive reply", "followed up": "Followed up", "recruiter screen": "Recruiter screen"
};
function caption(value) {
  return Object.hasOwn(captions, value) ? captions[value] : readable(value);
}
function outcomesPage() {
  const {weeks, totals, rates, earlierApplications, firstWeek} = listing.stats;
  const series = Object.entries(weeks).reverse();
  $("subheading").textContent = firstWeek ? "Since " + localDate(firstWeek) : "Your application history";
  const first = {Applications: "Applied", Contacted: "People contacted", Replies: "Replied", Interviews: "Interviews"};
  const tile = (label, n) => el("div", "", el("b", "", n ?? "—"), el("span", "muted small", label));
  const cards = el("div", "panel funnel", Object.entries(first).map(([key,label]) => tile(label, totals[key])));
  const max = Math.max(1,...Object.values(weeks));
  const bars = el("div", "panel bars small", series.map(([day, count]) => {
    const bar = el("progress");
    bar.max = max;
    bar.value = count;
    bar.setAttribute("aria-label", localDate(day));
    return [el("span", "", localDate(day)), bar, el("b", "", count)];
  }).flat());
  const table = el("table", "", el("thead", "", el("tr", "",
    ["Group","Breakdown","Measure","Count","Rate"].map(t => el("th", "", t)))),
    el("tbody", "", rates.map(row => el("tr", "",
      [caption(row.section), caption(row.label), caption(row.measure), row.count + " of " + row.total,
        row.total ? (100*row.count/row.total).toFixed(1) + "%" : "—"].map(t => el("td", "", t))))));
  const summary = el("div", "", cards, el("section", "group", heading("Applications by week"),
      series.length ? bars : el("div", "panel empty", "Weekly totals will appear after your first application."),
      earlierApplications > 0 && note(earlierApplications + (earlierApplications === 1 ?
        " application came earlier." : " applications came earlier."))),
    el("section", "group", heading("All counts"), el("div", "panel totals",
      Object.entries(totals).filter(([name]) => !(name in first)).map(([name,n]) => tile(caption(name), n)))));
  return [summary, el("section", "group", heading("Rates"), el("div", "panel rates",
      note("Counts use distinct jobs or people. Shared backgrounds can overlap. Recent applications have had less time for replies."), table))];
}

function selectedOpening() {
  return openings.find(item => item.job.ref === openRef && (view !== "people" || item.person === detail?.person));
}
function showDetail(item, person) {
  $("open-job")?.remove();
  for (const row of openings) row.button.setAttribute("aria-expanded", String(row === item));
  if (item) {
    const parent = split() ? $("board") : item.button.closest(".entry");
    parent.append(expanded(item.job, person));
  }
  fitRail();
}
function closeDetail() {
  const item = selectedOpening();
  pendingOpening = openRef = detail = null;
  showDetail(null);
  item?.button.focus({preventScroll: true});
}
async function selectOpening(item, automatic = false) {
  if (!automatic && item === selectedOpening() && !split()) return closeDetail();
  pendingOpening = item;
  const data = await trackingRequest({action: "detail", ref: item.job.ref});
  // A newer search or row selection can finish before this request.
  if (pendingOpening !== item) return;
  pendingOpening = null;
  openRef = item.job.ref;
  detail = {...data, person: item.person};
  showDetail(item);
  if (!automatic && (!split() || $("open-job").getBoundingClientRect().top < 0)) {
    $("open-job").scrollIntoView({block: "start"});
  }
}
function render(person) {
  pendingOpening = null;
  openings = [];
  const sections = {applied: appliedPage, people: peoplePage, archive: archivePage, outcomes: outcomesPage};
  $("groups").replaceChildren(...sections[view]().filter(Boolean));
  $("reverse").replaceChildren();
  if (listing.undo && view !== "outcomes") {
    const job = jobs.get(listing.undo.ref);
    const receipt = listing.undo.receipt;
    $("reverse").append(focusScope(button("Undo last update for " + job.title + " at " + job.company,
      () => changeTracking({action: "undo", receipt}), "quiet small"), "undo", receipt));
  }
  const item = selectedOpening();
  if (item && detail?.ref === openRef) return showDetail(item, person);
  openRef = detail = null;
  showDetail(null);
  const first = item || (split() && openings[0]);
  if (first) return selectOpening(first, true);
}
async function loadTracking(data, person, idle = false) {
  const fresh = data || await trackingRequest({action: "list"});
  if (idle && !site.idle()) return;
  const next = new Map(fresh.jobs.map(j => [j.ref, {...j, people: []}]));
  for (const p of fresh.contacts) next.get(String(p.job_id)).people.push(p);
  let updated = detail;
  if (detail && next.has(openRef) && (!idle || detail.version !== next.get(openRef).version)) {
    const loaded = await trackingRequest({action: "detail", ref: openRef});
    updated = {...loaded, person: person === null ? undefined : person || detail?.person};
  }
  if (idle && !site.idle()) return;
  listing = fresh;
  jobs = next;
  detail = updated;
  site.badge(listing.due);
  return idle ? preserveView(() => render(currentContact)) : render();
}
function changeTracking(payload, person) {
  const receipt = payload.receipt || crypto.randomUUID();
  return run(async () => {
    const data = await trackingRequest({...payload, receipt});
    $("dialog").close();
    await loadTracking(data, payload.action === "add" && view !== "people" ? null : person);
    const undo = data.decisionUndo ? button("Undo", () => changeTracking({action: "undo", decision: true,
      receipt: data.decisionUndo})) : data.undo?.receipt === receipt && undoChange(receipt);
    toast(data.notice, undo);
  });
}
$("heading").textContent = titles[view];
$("groups").className = view;
$("search").hidden = !searchable;
if (searchable) {
  $("board").className = "board";
  $("lane").className = "lane";
  $("lane").tabIndex = 0;
  $("lane").setAttribute("role", "region");
  $("lane").setAttribute("aria-label", titles[view] + " jobs");
  $("search").oninput = async () => {
    offset = 0;
    try { await render(); }
    catch (error) { if (site.unlocked) toast(error.message); }
  };
  wide?.addEventListener("change", () => {
    const item = selectedOpening(), box = $("open-job");
    if (item && box) {
      // Only the details cross the scroll container boundary. Keep the
      // existing controls, disclosures and list, including the search field.
      const parent = split() ? $("board") : item.button.closest(".entry");
      if (parent.moveBefore) parent.moveBefore(box, null);
      else parent.append(box);
    } else if (split() && openings.length) run(() => selectOpening(openings[0], true));
  });
}
$("log").hidden = view !== "applied";
$("log").onclick = () => {
  const box = el("textarea");
  box.name = "urls";
  box.rows = 5;
  box.required = true;
  modal("Log an application", [el("label", "", "Paste one public job link per line.", box)],
    data => changeTracking({action: "log", urls: data.urls}));
};
if (site.unlocked) {
  run(() => loadTracking());
  setInterval(() => { if (site.unlocked && site.idle()) run(() => loadTracking(null, undefined, true)); }, 60000);
}
