"""A disposable, offline site with fictional jobs, people and résumé evidence."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import secrets
import signal
import sqlite3
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from jobagent import applications, contact_cards, outreach, followups, tracking, review_web, today as today_page
from jobagent.db import SCORE_REVISION, connect_db, initialize_db
from jobagent.pipeline import review_desk, reviews
from jobagent.providers import nemotron
from jobagent.pipeline.contact_rank import Contact, opening_key


# Company, title, track, focus, days since delivery. Undelivered jobs are for Practice.
_JOBS = (
    ("Ribbon Works", "Product data scientist", "ds", "checkout experiments", 0),
    ("Juniper Kite", "Credit risk analyst", "da", "loan performance", 0),
    ("North Cloud Labs", "Strategic finance associate", "biz", "pricing and unit economics", 0),
    ("Marble Finch", "Decision scientist", "ds", "customer retention", 1),
    ("Oak and Anchor", "Business operations analyst", "biz", "shipping costs", 2),
    ("Harbor Paper", "Strategy analyst", "biz", "new markets", 11),
    ("Sage Ledger", "Pricing analyst", "da", "subscriptions", 8),
    ("Cobalt Orchard", "Risk analyst", "da", "credit limits", 16),
    ("Elm Carousel", "Analytics associate", "da", "sales forecasts", 6),
    ("Birch Lantern", "Data analyst", "da", "inventory planning", None),
    ("Puzzle Harbor", "Data scientist", "ds", "experiment design", None),
    ("Kestrel Loom", "Product analyst", "da", "product usage", None),
    ("Copper Meadow", "Data analyst", "da", "reader engagement", None),
    ("Tandem Fern", "Data scientist", "ds", "demand forecasting", None),
    ("Cedar Finch", "Operations analyst", "da", "fulfillment times", 9),
    ("Lake Thread", "Product analyst", "da", "member growth", 3),
    ("Paper Lantern", "Finance analyst", "biz", "seasonal planning", 24),
    ("Quartz Lane", "Risk analyst", "da", "risk modeling", 121),
    ("Blue Fable", "Supply analyst", "da", "supply planning", 27),
    ("Orbit Elm", "Data scientist", "ds", "delivery costs", 29),
    ("Willow Metric", "Growth analyst", "da", "product discovery", 21),
)
_PEOPLE = {
    1: ("Emery Example", "Experimentation lead"),
    2: ("Priya Sample", "Senior recruiter, risk"),
    6: ("Leo Placeholder", "Strategy manager"),
    7: ("Taylor Example", "Pricing lead"),
    15: ("Noor Mockup", "Operations manager"),
}
_APPLICATIONS = {6: "applied", 7: "interview", 8: "rejected", 9: "recruiter screen",
                 15: "applied", 16: "applied", 17: "applied", 18: "applied", 19: "withdrawn", 20: "accepted"}


_DETAILS = {
    1: ("US remote", 6, "Ribbon Works helps independent shops sell online. You'll be the first data scientist "
        "on the checkout team, working with two product managers and six engineers.\n"
        "Our shops sell everything from handmade notebooks to replacement parts for old bicycles. Some ship "
        "a handful of orders a week. Others take hundreds in the hour after a new collection goes live. "
        "A single checkout average can hide very different experiences for those two groups.\n"
        "Last spring we tried showing delivery dates before a shopper enters a street address. More people "
        "started checkout, but small shops received more questions about shipping. We want to know which "
        "promises we can make reliably and where a range of dates would serve shoppers better.\n"
        "About the team\n"
        "You'll report to the experimentation lead. On Mondays we read a few support conversations together "
        "and pick a question to investigate. Most of the week is yours to plan. On Fridays we share a short "
        "note with the merchants who helped us test a change.\n"
        "The engineers own the event stream and the data warehouse. You'll work with them on definitions, "
        "check that new events tell the story you expect and make it possible to repeat last month's analysis "
        "even after a new checkout design ships.",
        ["Own experiment design for checkout and pricing, from hypothesis to decision",
         "Define the metrics the team is measured on, and keep them honest",
         "Build models that explain why shoppers leave before paying",
         "Trace a purchase from cart to receipt with an engineer. Look for missing payment attempts and "
         "duplicate orders, then agree on a check that will catch the next recording error.",
         "Compare how first-time buyers and returning customers use saved addresses. Look at both completed "
         "orders and requests to correct a shipment after payment.",
         "Plan a pilot with a small group of merchants before opening a test to every shop. Decide how long "
         "to run it and which signs of customer frustration should stop it early.",
         "Write a short decision memo after each test. Explain what changed, what remains uncertain and "
         "which question the team should take up next.",
         "Present findings to leadership every month"],
        ["3 or more years in product analytics or data science", "Strong SQL and Python",
         "Experience designing and reading A/B tests", "Clear writing for people who don't work in data",
         "Experience investigating a surprising result by checking the underlying records and talking to "
         "the people who collected them",
         "Comfort choosing between a quick estimate for an everyday decision and a longer study for a change "
         "that affects every merchant"],
        "Marketplace or payments experience", "$135,000 to $160,000"),
    2: ("New York, hybrid", 14, "Juniper Kite lends to small businesses. The risk team decides who gets "
        "approved and at what price. You'll spend three days a week in the New York office.",
        ["Forecast losses for new loans", "Track early warning signs across the portfolio",
         "Recommend changes to approval rules"],
        ["2 or more years in risk or credit analytics", "SQL and either Python or R",
         "Comfort explaining trade-offs to business partners"], "Experience with commercial lending",
        "$115,000 to $130,000"),
    3: ("Seattle, hybrid", 21, "You'll support the finance lead on planning, pricing, and board materials. "
        "Your partners will include the heads of sales and engineering.",
        ["Maintain the operating model", "Analyze pricing and unit economics", "Prepare monthly business reviews"],
        ["2 to 5 years in finance, consulting, or business operations", "Advanced spreadsheet modeling"],
        "Experience at a software company", ""),
    5: ("San Francisco, CA", 10,
        "Oak and Anchor ships small furniture kits. Help our dispatchers decide when to combine orders "
        "and when a second truck is worth the cost.",
        ["Compare shipping prices under three route plans.",
         "Explain changes in delivery times to dispatchers.",
         "Use shipment records to estimate late delivery costs."],
        ["Experience with statistical modeling of delivery delays.",
         "Evaluate demand forecasts in Python.", "Use SQL to investigate fulfillment errors."],
        "Experience working in a warehouse.", "$110,000 to $135,000"),
}


def _description(job, company, focus):
    place, hours, intro, work, needs, extra, salary = _DETAILS.get(job, (
        "San Francisco, CA", job * 2, f"Join {company} to study {focus}. Our team helps managers decide "
        "where to invest next quarter. You'll report to the head of planning.",
        [f"Analyze weekly trends in {focus}.", "Explain the results to the product team and recommend a change."],
        ["Three years of experience building demand forecasts.", "Experience writing SQL queries for large datasets."],
        "Experience with statistical modeling in Python.", ""))
    body = "\n".join(["About the role", intro, "What you'll do", *work, "What you'll need", *needs,
                      "Nice to have", extra, "Compensation and benefits",
                      *([f"Base salary {salary} per year."] if salary else []),
                      "We offer equity, health coverage and two team weeks a year."])
    if job == 1:
        body += (
            "\nWe also cover a home office setup and an annual learning budget. Our team weeks rotate between "
            "regional offices. We arrange travel and provide a remote option for anyone who can't attend."
            "\nInterview process"
            "\nThe first conversation is a half hour with the hiring manager about a recent decision you helped "
            "a team make. Bring an example you can discuss without sharing confidential material."
            "\nNext, we'll look at a small set of fictional orders together. You'll have time to ask questions, "
            "sketch a comparison and talk through what the data can tell us. There is no take-home assignment."
            "\nThe final visit includes a conversation with a product manager and an engineer. We'll leave time "
            "for your questions about the role, the team and the shops we serve."
        )
    assessment = dict(work_reason=work[0], checks=[
        dict(requirement=needs[1], support="meets", type="required", ids=["demo-3" if job == 3 else "demo-1"]),
        dict(requirement=needs[0], support="partial", type="required", gap="scope", note="Not clear from your resume.")])
    if job == 5:
        assessment["checks"] = [
            dict(requirement=needs[1], support="meets", type="required", ids=["demo-2"]),
            dict(requirement=needs[0], support="partial", type="required", gap="method", ids=[],
                 note="Not clear from your resume: statistical modeling of delivery delays."),
            dict(requirement=needs[2], support="unverified", type="required", ids=["demo-1"]),
            dict(requirement=work[0], support="unverified", type="duty", ids=["demo-3"]),
            dict(requirement=work[1], support="unverified", type="duty", ids=["demo-2"]),
            dict(requirement=work[2], support="unverified", type="duty", ids=[]),
        ]
    assessment.update(scorer=nemotron.NAME, match=.65)
    for check in assessment["checks"]:
        check["covered"] = {"meets": "most", "partial": "some"}.get(check["support"])
    if job == 3:
        del assessment["checks"]
    return place, hours, body, assessment


def _contact(db, job, now, when):
    name, role = _PEOPLE[job]
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
    first = name.split()[0].lower()
    url = f"https://example.org/people/{first}"
    lead = Contact(name=name, role=role, profile=url, employer=row["company"], email="" if job == 2 else first + "@example.com",
                   category="recruiter" if "recruiter" in role else "team manager",
                   note=f"{name} works on the team hiring for this role.", opening_key=opening_key(row),
                   evidence=[dict(kind="current role", excerpt=role, url=url, at=now.isoformat()),
                             dict(kind="opening", excerpt=row["title"], url=row["url"], at=now.isoformat())])
    if job == 6:
        lead = replace(lead, x="leo_example")
    if job == 1:
        alt = replace(lead, profile="https://example.org/people/rowan", name="Rowan Fiction",
                      role="Product recruiter", category="recruiter", email="", evidence=[],
                      note="Recruits for the checkout team.")
        lead = replace(lead, email="emery.example.experimentation-team@ribbonworks.example.com",
                       x="emery_example", shared=["Example University"], alternatives=[asdict(alt)],
                       note="Leads experimentation for the checkout team.")
    db.execute("""INSERT INTO contact_cache(job_id,checked_at,retry_after,result,profile)
                  VALUES(?,?,?,?,?)""", (job, int(now.timestamp()), int(now.timestamp()) + 86400,
                                         json.dumps(asdict(lead)), url))
    contact_cards.remember(db, job, lead, int(when.timestamp()))
    link = outreach.link_for(db, job, url)
    if job in (6, 7):
        outreach.transition(db, link, "contacted", when, channel="email")
        if job == 6:
            # Keep the example due even if the installation normally disables reminders.
            db.execute("UPDATE contact_openings SET due=? WHERE id=?",
                       (outreach.after_business_days(when, 5), link["id"]))
        else:
            outreach.transition(db, outreach.link_for(db, job, url), "replied", when + timedelta(days=1))


def seed(path, *, now=None):
    now = now or datetime.now(UTC)
    local = now.astimezone(outreach.ZONE)
    initialize_db(path)
    config = path.parent / "config.yaml"
    config.write_text(json.dumps({
        "selection": {"posting_max_age_days": 30, "score_scale": 10},
        "tracks": {name: {"title_query": query} for name, query in (
            ("da", '"data analyst" OR "product analyst"'), ("ds", '"data scientist"'),
            ("mle", '"machine learning engineer"'))},
    }), encoding="utf-8")
    (path.parent / "master_resume.yaml").write_text(json.dumps({"bullets": [
        {"id": "demo-1", "text": "Used SQL and Python to measure customer retention at Birch Lantern."},
        {"id": "demo-2", "text": "Evaluated demand forecasts in Python and presented results to the product team."},
        {"id": "demo-3", "text": "Built a spreadsheet model to forecast revenue under three pricing plans."},
    ]}), encoding="utf-8")
    with connect_db(path) as db:
        db.row_factory = sqlite3.Row
        for job, (company, title, track, focus, age) in enumerate(_JOBS, 1):
            when = local - timedelta(days=age or 0)
            delivered = when.astimezone(UTC)
            place, hours, body, assessment = _description(job, company, focus)
            posted = (delivered - timedelta(hours=hours)).isoformat()
            url = f"https://example.com/jobs/{job}"
            db.execute("""INSERT INTO jobs(id,source,company,title,location,url,raw_text,posted_at,first_seen_at,dedupe_key)
                          VALUES(?,?,?,?,?,?,?,?,?,?)""",
                       (job, "demo", company, title, place, url, body, posted, posted, url))
            applications.index_link(db, job, url)
            if job == 5:
                assessment.update(match=.32, distributions={"fit": [0]*5 + [.6, .4, 0, 0, 0],
                                                            "work": [0]*5 + [.2, 0, .8, 0, 0]})
            fit = 6 if job == 5 or age is None else 9 if job == 2 else 8
            db.execute("""INSERT INTO job_scores(job_id,model,track,fit,work_alignment,score_revision,reason,
                          evidence,assessment,scored_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                       (job, nemotron.NAME, track, fit, 9 if job == 1 else 8, SCORE_REVISION, f"Experience analyzing {focus}.",
                        json.dumps([assessment["work_reason"]]), json.dumps(assessment), posted))
            if age is None:
                continue
            day = when.date().isoformat()
            if job == 5:
                db.execute("INSERT INTO stretch_picks(job_id,pick_date,rank,delivered_at) VALUES(?,?,1,?)",
                           (job, day, delivered.isoformat()))
            else:
                db.execute("""INSERT INTO picks(job_id,pick_date,rank,track,score_revision,delivered_at)
                              VALUES(?,?,?,?,?,?)""",
                           (job, day, job if age == 0 else 1, track, SCORE_REVISION, delivered.isoformat()))
            db.execute("INSERT INTO job_availability VALUES(?,?,'active','demo',?,?,?,NULL)",
                       (job, url, url, now.timestamp(), now.timestamp() + 86400))
            if job == 4:
                db.execute("INSERT INTO feedback(job_id,action,created_at) VALUES(4,'later',?)", (delivered.isoformat(),))
            if job == 21:
                db.execute("INSERT INTO feedback(job_id,action,reason,created_at) VALUES(21,'skip','pay',?)",
                           (delivered.isoformat(),))
            if job in _APPLICATIONS:
                applications._apply(db, job, delivered.isoformat())
            if job in _PEOPLE:
                _contact(db, job, now, delivered)
    for job, state in _APPLICATIONS.items():
        if state != "applied":
            outreach.application(path, str(job), 0, state, f"demo-stage-{job}", now - timedelta(days=2))
    from jobagent.pipeline.filters import load_filter_policy
    followups.reject_silent(path, load_filter_policy(config), now)
    batch = reviews.batch(path, config, now=now)
    for item, work, fit in zip(batch, (9, 6), (8, 7)):
        reviews.record(path, item.job_id, work, fit)
    return config


def practice(path, config, request):
    action = request.get("action") if isinstance(request, dict) else None
    if action == "employer":
        key = request.get("id")
        if type(key) is not int or not 0 < key < 2**63 or not (item := reviews.by_id(path, key)):
            raise ValueError("Choose a practice job.")
        return dict(status="active", url=item.url)
    if action in ("next", "history", "pending", "rate", "pass", "edit", "open", "manual", "evidence", "answer"):
        return review_desk.respond(path, config, request)
    raise ValueError("Unknown practice request.")


def today(path, policy, request, *, resume_path=None):
    action = request.get("action") if isinstance(request, dict) else None
    if action not in ("list", "detail", "applied", "skip", "later", "undo", "edit", "add", "contacted"):
        raise ValueError("Unknown Today request.")
    return today_page.respond(path, policy, request, demo=True, resume_path=resume_path)


def tracker(path, policy, request, *, resume_path=None):
    action = request.get("action") if isinstance(request, dict) else None
    if action not in ("list", "detail", "badge", "log", "stage", "outreach", "reopen", "undo",
                      "snooze", "add", "edit", "contacted", "research"):
        raise ValueError("Unknown tracking request.")
    if action == "log" and isinstance(request.get("urls"), str):
        for line in request["urls"].splitlines():
            if line.strip() and urlsplit(applications.public_link(line) or "").hostname not in ("example.com", "example.org"):
                raise ValueError("Use example.com or example.org job links in the demo.")
    result = tracking.respond(path, policy, request, demo=True, resume_path=resume_path)
    if result.get("undo") and result["undo"]["receipt"].startswith("demo-stage-"):
        result["undo"] = None
    return result


def run(port=None):
    grant = review_web.Access(review_web.DEMO_PORT if port is None else review_web._port(port),
                              secrets.token_urlsafe(32))
    # Unwind the temporary directory on a normal termination signal as well as Ctrl+C.
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    # The disposable demo runs in its own process with a fixed example schedule.
    saved_delay = os.environ.pop("JOBAGENT_FOLLOWUP_DAYS", None)
    try:
        with TemporaryDirectory(prefix="jobagent-demo-") as directory:
            path = Path(directory) / "agent.db"
            review_web.foreground(path, seed(path), grant, demo=True)
    finally:
        if saved_delay is not None:
            os.environ["JOBAGENT_FOLLOWUP_DAYS"] = saved_delay
        signal.signal(signal.SIGTERM, previous)
