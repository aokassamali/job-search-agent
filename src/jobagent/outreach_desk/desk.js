"use strict";
const $ = id => document.getElementById(id);
const preview = window.fictionalPreview;
const token = location.hash.slice(1);
if (token) history.replaceState(null, "", location.pathname);
let store, current, busy = false, timer, edited = {};
const filters = ["All activity", "Follow-ups due", "Review", "Awaiting reply", "Today", "This week",
  "Applications", "Pasted links", "Replies", "Referrals", "Unapplied", "Closed roles"];

function node(tag, value, cls) {
  const el = document.createElement(tag);
  if (value != null) el.textContent = String(value);
  if (cls) el.className = cls;
  return el;
}
function button(label, fn, cls) {
  const el = node("button", label, cls);
  el.onclick = fn;
  return el;
}
function picker(label, options, callback) {
  const el = node("select");
  el.setAttribute("aria-label", label);
  el.add(new Option(label, ""));
  for (const option of options) el.add(new Option(option, option));
  el.onchange = () => { if (el.value) callback(el.value); el.value = ""; };
  return el;
}
function link(url, title) {
  if (!/^https?:\/\//i.test(url)) return node("span",title);
  const a = node("a", title + " ↗");
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}
function line(parent, ...items) {
  const row = node("div", null, "bar");
  row.append(...items);
  parent.append(row);
}
const note = v => node("p", v, "muted");
const badge = (v, hot) => node("span", v, hot ? "badge warn" : "badge");
const date = stamp => new Date(stamp*1000).toLocaleDateString("en-US",
  {month:"short",day:"numeric",year:"numeric",timeZone:store.zone});
function expandable(title, rows) {
  const box = node("details");
  box.append(node("summary", title));
  for (const row of rows) box.append(typeof row === "string" ? note(row) : row);
  return box;
}
function includes(job, choice) {
  const people = job.people;
  switch (choice) {
    case "All activity": return true;
    case "Today": return job.applied === store.today;
    case "This week": {
      const day = new Date(store.today+"T12:00:00Z");
      day.setUTCDate(day.getUTCDate() - (day.getUTCDay()+6)%7);
      return job.applied && job.applied >= day.toISOString().slice(0,10);
    }
    case "Review": return people.some(p => p.available && p.state === "suggested");
    case "Follow-ups due": return people.some(p => p.dueNow);
    case "Awaiting reply": return people.some(p => ["contacted","follow-up sent"].includes(p.state));
    case "Pasted links": return job.pasted;
    case "Applications": return job.applied;
    case "Unapplied": return !job.applied;
    case "Closed roles": return job.closed;
    case "Replies": return people.some(p => p.history.some(h =>
      ["positive reply","replied","referred","declined","conversation scheduled"].includes(h.action)));
    case "Referrals": return people.some(p => p.history.some(h => h.action==="referred"));
    default: return job.state === choice;
  }
}
function activity(on) {
  $("board").hidden = !on; $("report").hidden = on;
  $("work").classList.toggle("current", on);
  $("insights").classList.toggle("current", !on);
}
function render() {
  if (!store) return;
  const selected = $("filter").value;
  const term = $("query").value.toLowerCase().trim();
  const jobs = store.jobs.filter(j => includes(j,selected) &&
    [j.company,j.title,j.source,j.family,j.url,...j.people.flatMap(p=>[p.name,p.role,p.profile])]
    .join(" ").toLowerCase().includes(term));
  jobs.sort((a,b)=>Number(includes(b,"Follow-ups due"))-Number(includes(a,"Follow-ups due")));
  $("summary").replaceChildren();
  for (const label of ["Today","This week","Review","Follow-ups due","Awaiting reply","Replies"]) {
    const n = store.stats.totals[label];
    const el = button("", () => {
      $("filter").value = selected === label ? filters[0] : label;
      $("query").value = ""; activity(true); render();
    }, selected === label ? "selected" : label === "Follow-ups due" && n ? "urgent" : "");
    el.append(note(label),node("strong",n)); $("summary").append(el);
  }
  $("count").textContent = jobs.length + (jobs.length === 1 ? " opening" : " openings");
  const job = jobs.find(j=>j.ref===current) || jobs[0];
  current = job?.ref;
  $("list").replaceChildren(); $("detail").replaceChildren();
  if (!job) {
    $("list").append(node("p","No matching openings.","empty"));
    $("detail").append(note("Try another filter or log an application with its public URL."));
    return;
  }
  for (const item of jobs) {
    const selected = item === job;
    const el = button("", () => {
      current = item.ref; render();
      if (innerWidth <= 940) $("detail").scrollIntoView({block:"start"});
    }, "job" + (selected ? " selected" : ""));
    el.setAttribute("aria-pressed",String(selected));
    const due = includes(item,"Follow-ups due");
    line(el,node("b",item.company),badge(due ? "Follow-up due" : item.state,due));
    el.append(node("strong",item.title),note([item.applied || item.shown,item.source,
      item.people.length ? item.people.length+(item.people.length===1?" contact":" contacts") : ""].filter(Boolean).join(" · ")));
    $("list").append(el);
  }
  details(job);
}
function details(job) {
  const main = $("detail");
  line(main,node("div",job.company,"eyebrow"),badge(job.closed ? "Posting closed" : job.state,job.closed));
  main.append(node("h2", job.title),note([job.tier, job.family, job.pasted ? "pasted link" : "",
    job.applied ? "Applied "+job.applied : "",job.work ? "Work "+job.work : "",job.fit ? "Fit "+job.fit : ""]
    .filter(Boolean).join(" · ")));
  const actions = node("div",null,"actions");
  const stages = job.applied ? store.stages.slice(2) : store.stages.slice(0,2);
  actions.append(link(job.url,"Posting"),picker("Application status",stages.filter(s=>s!==job.state),
    value=>run({action:"stage",ref:job.ref,version:job.version,value})));
  if (job.method) actions.append(button(job.method==="manual"?"Check & research · Monid":"Check contacts",
    ()=>run({action:"research",ref:job.ref})));
  main.append(actions);
  if (job.history.length) main.append(expandable("Application history",
    job.history.map(h=>date(h.stamp)+" · "+h.state)));
  if (!job.people.length) main.append(note(job.method ?
    "Use Check to revalidate the opening. Research is limited to available provider allowances." :
    "No current suggestions. Research requires a recent, linked and active opening."));
  for (const person of job.people) contact(main,job,person);
}
function contact(main,job,p) {
  const section = node("div",null,"person");
  const update = (value,channel="unspecified")=>run({action:"outreach",id:p.id,version:p.version,value,channel});
  if (p.available) section.append(node("div", p.slot===0?"Primary contact":"Alternative","eyebrow"));
  line(section,node("h3",p.name || "Saved contact #"+p.person),badge(p.dueNow?"Follow-up due":p.state,p.dueNow));
  section.append(note(p.role || p.category));
  if (p.note) section.append(node("p",p.note));
  if (p.shared.length) section.append(badge("Shared · "+p.shared.join(", ")));
  if (p.angle) section.append(node("p",p.angle));
  if (p.due) section.append(note("Follow-up · "+date(p.due)));
  const actions = node("div",null,"actions");
  actions.append(link(p.profile,"Profile"));
  if (p.email) section.append(note("Provider-verified work email · "+p.email));
  if (p.available) {
    actions.append(button("Draft",()=>run({action:"draft",ref:job.ref,id:p.id}),"primary"));
    if (p.state==="suggested") actions.append(button("Reviewed",()=>update("reviewed")));
    actions.append(picker("Mark contacted via…",store.channels,channel=>update("contacted",channel)));
  } else if (["suggested","reviewed"].includes(p.state)) {
    section.append(note("Evidence needs a fresh check before reuse."));
  } else if (!["closed","declined","dismissed"].includes(p.state)) {
    const options = store.actions.filter(v => !["reviewed","contacted",p.state].includes(v) &&
      (v!=="dismiss reminder" || p.due) && (v!=="snooze" || p.dueNow) && (v!=="follow-up sent" || p.state==="contacted"));
    actions.append(picker("Update conversation",options,update));
    if (p.dueNow) actions.append(button("Snooze 2 days",()=>update("snooze")),button("Replied",()=>update("replied"),"primary"));
  }
  actions.append(picker("Give feedback",store.feedback,update));
  section.append(actions);
  const rows = [...(p.evidence||[]).map(e=>{
    const el = note(date(new Date(e.at).getTime()/1000)+" · "+e.kind+" · "+e.excerpt+" ");
    el.append(link(e.url,"Source")); return el;
  })];
  if (p.breakdown) rows.push("Ordering points · "+Object.entries(p.breakdown).map(([k,v])=>k+" "+v).join(" / "));
  for (const h of p.history) rows.push(date(h.stamp)+" · "+h.action);
  for (const f of p.feedback) rows.push("Feedback · "+f);
  if (rows.length) section.append(expandable("Evidence & history",rows));
  main.append(section);
}
function report() {
  const el = $("report"); el.replaceChildren();
  const totals = node("div", null, "metrics");
  for (const [key,value] of Object.entries(store.stats.totals).slice(6)) {
    const t = node("div",null,"tile"); t.append(note(key),node("strong",value ?? "—")); totals.append(t);
  }
  el.append(totals);
  function panel(title,text) {
    const section = node("section",null,"section");
    section.append(node("h2",title),note(text)); el.append(section);
    return section;
  }
  const weekly = panel("Applications by week","Weeks start on Monday in "+store.zone+".");
  for (const [day,count] of Object.entries(store.stats.weeks)) line(weekly,node("span",day),node("strong",count));
  const metrics = panel("Observed rates","Counts use unique openings or people. Affiliations overlap. Recent applications have less time to receive replies. These comparisons cannot establish cause.");
  const table = node("table");
  const headers = node("tr");
  for (const h of ["Group","Segment","Measure","Count","Rate",""]) headers.append(node("th",h));
  table.append(headers);
  for (const r of store.stats.rates) {
    const tr = node("tr");
    for (const t of [r.section,r.label,r.measure,r.count+" / "+r.total,r.total?(100*r.count/r.total).toFixed(1)+"%":"—"])
      tr.append(node("td",t));
    const cell = node("td"), bar = node("progress"); bar.max = r.total || 1; bar.value = r.count;
    cell.append(bar); tr.append(cell); table.append(tr);
  }
  metrics.append(table);
}
function measureDraft() { $("length").textContent = $("copy").value.length+" characters"; }
function format() { $("copy").value = edited[$("medium").value]; measureDraft(); }
function compose(data) {
  edited = {connection:data.connection,message:data.message,email:data.subject+"\n\n"+data.email};
  $("grounding").textContent = [data.status, data.shared, data.fact ? "Résumé fact "+data.fact : ""].filter(Boolean).join(" · ");
  format(); $("compose").showModal();
}
async function run(request={action:"list"},quiet=false) {
  if (busy) {
    if (!quiet) $("status").textContent="Another action is in progress. Wait for it to finish and try again.";
    return;
  }
  if (preview && request.action!=="list") {
    $("status").textContent="Fictional preview · updates and lookups are disabled."; return;
  }
  busy=true;
  if (!quiet) $("status").textContent=request.action==="research"?"Checking the opening and available evidence…":"Loading…";
  try {
    let data=preview;
    if (!data) {
      if (!token) throw Error("Open the complete private link printed in WSL.");
      const reply=await fetch("/api",{method:"POST",headers:{Authorization:"Bearer "+token,"Content-Type":"application/json"},
        body:JSON.stringify({...request,receipt:crypto.randomUUID()})});
      data=await reply.json();
      if (!reply.ok) throw Error(data.error || "Request failed.");
    }
    $("status").textContent=data.notice || "";
    if (request.action==="draft") { compose(data); return; }
    store=data;
    if (!$("filter").options.length) for (const item of [...filters,...store.stages]) $("filter").add(new Option(item,item));
    const people=new Map();
    for (const p of store.contacts) {
      if (p.state==="dismissed" || (!p.available && p.state==="suggested")) continue;
      const key=String(p.job_id);
      if (!people.has(key)) people.set(key,[]);
      people.get(key).push(p);
    }
    for (const j of store.jobs) j.people=people.get(j.ref) || [];
    $("day").textContent=store.today+" · "+store.zone.replaceAll("_"," ");
    $("time").textContent=preview?"Fictional data":"Updated "+new Date().toLocaleTimeString();
    if (preview) $("scope").textContent="Read-only preview";
    if (request.action==="log") { $("query").value=""; $("filter").value="Applications"; }
    render(); report();
  } catch(error) {
    $("status").textContent=error.message+" Refresh to check saved changes.";
  } finally { busy=false; }
}
$("work").onclick=()=>activity(true);
$("insights").onclick=()=>activity(false);
$("filter").onchange=render;
$("query").oninput=render;
$("refresh").onclick=()=>run();
$("new").onclick=()=>$("entry").showModal();
$("save").onclick=()=>{ $("entry").close(); run({action:"log",urls:$("links").value}); };
$("cancel").onclick=()=>$("entry").close();
$("close").onclick=()=>$("compose").close();
$("medium").onchange=format;
$("copy").oninput=()=>{ edited[$("medium").value]=$("copy").value; measureDraft(); };
$("clipboard").onclick=async()=>{
  try { await navigator.clipboard.writeText($("copy").value); $("length").textContent="Copied"; }
  catch { $("copy").select(); $("length").textContent="Use Ctrl+C"; }
};
if (!preview) timer=setInterval(()=>{
  if (!document.hidden && !document.querySelector("dialog[open],select:focus,input:focus,details[open]")) run({action:"list"},true);
},60000);
run();
