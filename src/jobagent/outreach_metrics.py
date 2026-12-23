"""Descriptive summaries. Jobs and unique profiles are separate units of observation."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from statistics import median

from jobagent.followups import automatic_label
from jobagent.outreach import REPLIED, TERMINAL


def summary(jobs, links, now, zone, reject_after_days=90):
    today = now.astimezone(zone).date()
    monday = today - timedelta(days=today.weekday())
    submitted = [j for j in jobs if j["applied"]]
    shown = [j for j in jobs if j["tier"] != "external"]
    events = defaultdict(set)
    by_week = Counter()
    for j in submitted:
        for e in j["history"]:
            if e["state"] not in TERMINAL:
                events[e["state"]].add(j["ref"])
        # Rounds are milestones. A final result only counts while it is current.
        if j["final"]:
            result = j["history"][-1]
            events[result.get("label", result["state"])].add(j["ref"])
        day = datetime.fromisoformat(j["applied"]).date()
        by_week[day - timedelta(days=day.weekday())] += 1
    first = min(by_week, default=None)
    weeks = {}
    cutoff = monday - timedelta(weeks=11)
    week = monday
    while first and week >= max(first, cutoff):
        weeks[str(week)] = by_week[week]
        week -= timedelta(weeks=1)
    earlier = sum(count for week, count in by_week.items() if week < cutoff)
    contacts, replies, positive, referrals = {}, {}, set(), set()
    accepted, followed, outstanding, channels = set(), set(), set(), defaultdict(set)
    by_background, by_type = defaultdict(set), defaultdict(set)
    sent_jobs = set()
    for link in links:
        person, job = link["person"], str(link["job_id"])
        if set(link["feedback"]) & {"correct person", "good suggestion"}:
            accepted.add(person)
        for event in link["history"]:
            action, stamp = event["action"], event["stamp"]
            if action == "contacted":
                contacts[person] = min(stamp, contacts.get(person, stamp))
                sent_jobs.add(job)
                for group in link["shared"] or ["none documented"]:
                    by_background[group].add(person)
                category = link["category"]
                group = ("recruiters" if "recruiter" in category else "managers" if "manager" in category
                         else "peers" if "member" in category else "unknown")
                by_type[group].add(person)
                channels[link["channel"]].add(person)
            elif action in REPLIED:
                replies[person] = min(stamp, replies.get(person, stamp))
                if action in ("positive reply", "conversation scheduled", "referred"):
                    positive.add(person)
                if action == "referred":
                    referrals.add(person)
            elif action == "follow-up sent":
                followed.add(person)
        if link["state"] in ("contacted", "follow-up sent"):
            outstanding.add(person)
    times = [(t - contacts[p]) / 3600 for p, t in replies.items() if p in contacts and t >= contacts[p]]
    due = {p["person"] for p in links if p["dueNow"]}
    old = {p for p, t in contacts.items() if now.timestamp() - t >= 14 * 86400}
    cohorts = {"14+ days": old, "under 14 days": contacts.keys() - old}
    eligible = [j for j in submitted if j["eligibleAtApplication"]]
    totals = {
        "Applied today": sum(j["applied"] == str(today) for j in submitted),
        "Applied this week": by_week[monday],
        "Review": sum(p["available"] and p["state"] == "suggested" for p in links),
        "Follow-ups due": len(due), "Awaiting reply": len(outstanding - replies.keys()),
        "Replies": len(replies), "Referrals": len(referrals),
        "Applications marked as replied": len(events["replied"]),
        "Screens": len(events["recruiter screen"]), "Interviews": len(events["interview"]),
        "Offers": len(events["offer"]), "Applications": len(submitted), "Shown": len(shown),
        "Accepted suggestions": len(accepted), "Contacted": len(contacts), "Positive replies": len(positive),
        "Follow-ups sent": len(followed), "Response hours, median": round(median(times), 1) if times else None,
        "Timed replies": len(times),
    }
    totals["Fresh"] = sum(not j["final"] and not j.get("void") and not j.get("talking") for j in submitted)
    totals["The void"] = sum(bool(j.get("void")) for j in submitted)
    results = ["rejected", "withdrawn", "accepted"]
    if reject_after_days:
        results.append(automatic_label(reject_after_days))
    results.extend(k for k in events if k.startswith("No reply for ") and k not in results)
    for label in results:
        totals[label.capitalize()] = len(events[label])
    rates = []

    def rate(section, label, numerator, denominator, measure):
        rates.append(dict(section=section, label=str(label), count=numerator, total=denominator, measure=measure))

    rate("Coverage", "Age-eligible linked applications", sum(bool(j.get("suggested")) for j in eligible),
         len(eligible), "suggested")
    rate("Coverage", "Completed or currently due", len(followed), len(followed | due), "followed up")
    for field in ("tier", "family", "source", "work", "fit", "age"):
        groups = defaultdict(list)
        for j in shown:
            groups[j[field] if j[field] is not None else "unknown"].append(j)
        for group, items in sorted(groups.items(), key=lambda p: str(p[0])):
            rate("Shown by " + field, group, sum(bool(j["applied"]) for j in items), len(items), "applied")
    for section, groups in (("Affiliation", by_background), ("Contact type", by_type), ("Channel", channels),
                            ("Outreach age", cohorts)):
        for key, people in sorted(groups.items()):
            rate(section, key, len(people & replies.keys()), len(people), "replied")
    groups = defaultdict(set)
    for j in submitted:
        ref = j["ref"]
        mature = (today - datetime.fromisoformat(j["applied"]).date()).days >= 14
        groups["All applications"].add(ref)
        groups["14+ days" if mature else "under 14 days"].add(ref)
        groups["with outreach" if ref in sent_jobs else "without outreach"].add(ref)
        groups["Posting age when applied, " + j["timing"]].add(ref)
    for label, refs in sorted(groups.items()):
        for stage in ("recruiter screen", "interview", "offer", *results):
            rate("Outcomes", label, len(refs & events[stage]), len(refs), stage)
    return {"totals": totals, "weeks": weeks, "earlierApplications": earlier,
            "firstWeek": str(first) if first else None, "rates": rates}
