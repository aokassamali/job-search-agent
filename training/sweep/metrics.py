"""Offline rating and daily shortlist evaluation with immutable original ratings."""
from collections import Counter, defaultdict
from math import log2
from statistics import fmean
import random

from jobagent.pipeline import experiment as xp


def ratio(n, d):
    return n/d if d else None


def mode(p):
    return 1+p.index(max(p))


def expected(p):
    """Raw distribution mean on the 1–10 scale, nearest integer with half rounded up."""
    return min(10, int(.5+sum(i*v for i,v in enumerate(p,1))))


def tier(w, f, floor):
    if w >= max(7, floor) and f >= 7:
        return "target"
    if w >= max(9, floor) and f == 6:
        return "stretch"
    if floor <= w == 6 and f >= 8:
        return "backup"
    return "other"


def tags(w, f, floor):
    return {"old": w >= floor and f >= 8, "new": tier(w, f, floor) == "target"}


def event_probs(p, floor):
    work, fit = p["work"], p["fit"]
    a, b = sum(work[max(floor, 7)-1:]), sum(fit[6:])
    return dict(work=a, fit=b, new=a*b, old=sum(work[floor-1:])*sum(fit[7:]),
                stretch=sum(work[8:])*fit[5], backup=work[5]*sum(fit[7:]) if floor <= 6 else 0.)


def within_tier(row, rule):
    event = "new" if row["tier"] == "target" else row["tier"]
    value = row["q"].get(event, 0.) if rule == "prob" else 0.
    return value, row["w"], row["f"]


def tie_bounds(days, chosen, truth, rule, event):
    """Vary only the ID tiebreaker, holding each tier's number of slots constant."""
    low = high = 0
    mean = 0.
    for pool, take in zip(days, chosen, strict=True):
        def group(r):
            return r["tier"], within_tier(r, rule)
        for key, slots in Counter(map(group, take)).items():
            tied = [truth[r["i"]][event] for r in pool if group(r) == key]
            hits = sum(tied)
            low += max(0, slots-len(tied)+hits)
            mean += slots*hits/len(tied)
            high += min(slots, hits)
    return dict(tie_low=low, tie_mean=mean, tie_high=high)


def select(pool, rule):
    """Pool contains only model information, event probabilities, work floors and stable tie keys."""
    if rule in ("strict", "empty", "fill", "rank"):
        order = sorted(pool, key=lambda r: (r["old"], r["f"], r["w"], r["key"]), reverse=True)
        main = [r for r in order if r["old"]]
        sevens = [r for r in order if r["f"] == 7 and r["w"] >= r["floor"]]
        return {"strict": main, "empty": main or sevens, "fill": main + sevens, "rank": order}[rule][:3]
    if rule not in ("targets", "base", "mix", "prob"):
        raise ValueError("Unknown policy")
    lanes = defaultdict(list)
    for r in sorted(pool, key=lambda r: (*within_tier(r, rule), r["key"]), reverse=True):
        lanes[r["tier"]].append(r)
    stretch = lanes["stretch"][:1] if rule in ("mix", "prob") else []
    backup = lanes["backup"][:1] if rule != "targets" else []
    return (lanes["target"] + stretch + backup)[:3]


def dcg(values):
    return sum(gain/log2(i+2) for i, gain in enumerate(values[:3]))


def calibration(expected, actual):
    bins = defaultdict(list)
    for q, y in zip(expected, actual, strict=True):
        bins[min(4, int(5*q))].append(q-y)
    return {"brier": fmean((q-y)**2 for q, y in zip(expected, actual)),
            "ece": sum(abs(sum(group)) for group in bins.values())/len(actual),
            "mean": fmean(expected), "rate": fmean(actual)}


def metrics(cases, labels, rows, probs=None):
    if probs is not None and len(probs) != len(cases):
        raise ValueError("Missing probability vectors")
    days = defaultdict(list)
    truth = []
    for i, (c, y, p) in enumerate(zip(cases, labels, rows, strict=True)):
        floor = c["work_floor"]
        if floor not in (6, 8) or not c["review_day"] or c["job_id"] != y["job_id"]:
            raise ValueError("Day, floor or identifier mismatch")
        w, f = p["work"] or 0, p["fit"] or 0
        truth.append(dict(**tags(y["work"], y["fit"], floor),
                          work=y["work"] >= max(7, floor), fit=y["fit"] >= 7,
                          tier=tier(y["work"], y["fit"], floor), low=y["fit"] <= 4))
        days[c["review_day"]].append(dict(
            i=i, w=w, f=f, key=xp.digest(c["job_id"]), floor=floor, tier=tier(w, f, floor),
            q=event_probs(probs[i], floor) if probs is not None else {}, **tags(w, f, floor)))
    out = {}
    for task in xp.TASKS:
        delta = [p[task]-y[task] for p, y in zip(rows, labels) if p[task] is not None]
        hist = Counter(p[task] for p in rows)
        out[task] = dict(n=len(delta), mae=fmean(map(abs, delta)) if delta else None,
                         bias=fmean(delta) if delta else None, hist=[hist[j] for j in range(1,11)])
    out["severe"] = sum((p["fit"] or 0) >= 7 and y["low"] for p, y in zip(rows, truth))
    out["positives"] = {event: sum(y[event] for y in truth) for event in ("old", "new")}
    out["days"] = len(days)
    pairs = [(a, b) for day in days.values() for i, a in enumerate(day) for b in day[:i]]
    out["ties"] = ratio(sum((a["w"], a["f"]) == (b["w"], b["f"]) for a,b in pairs), len(pairs))
    if probs is not None:
        out["prob_ties"] = ratio(sum(a["q"]["new"] == b["q"]["new"] for a,b in pairs), len(pairs))
        out["cal"] = {}
        for event in ("work", "fit", "old", "new"):
            q = [r["q"][event] for day in days.values() for r in day]
            actual = [truth[r["i"]][event] for day in days.values() for r in day]
            out["cal"][event] = calibration(q, actual)
    out["policies"] = {}
    rules = ["strict", "empty", "fill", "rank", "targets", "base", "mix"]
    if probs is not None:
        rules.append("prob")
    for rule in rules:
        chosen = [select(pool, rule) for pool in days.values()]
        picked = [r for group in chosen for r in group]
        actual = [truth[r["i"]] for r in picked]
        m = dict(n=len(picked), empty=chosen.count([]), severe=sum(y["low"] for y in actual),
                 predicted=dict(Counter(r["tier"] for r in picked)),
                 observed=dict(Counter(y["tier"] for y in actual)))
        for event in ("old", "new"):
            hits = sum(y[event] for y in actual)
            ndcg = []
            for pool, take in zip(days.values(), chosen):
                ideal = dcg(sorted([truth[r["i"]][event] for r in pool], reverse=True))
                if len(pool) > 3 and ideal:
                    ndcg.append(dcg([truth[r["i"]][event] for r in take])/ideal)
            m[event] = dict(hits=hits, precision=ratio(hits, len(picked)),
                            recall=ratio(hits, out["positives"][event]), per3=hits/len(days),
                            ndcg=fmean(ndcg) if ndcg else None, eligible=len(ndcg))
            if rule in ("mix", "prob"):
                m[event].update(tie_bounds(days.values(), chosen, truth, rule, event))
        out["policies"][rule] = m
    return out


def criterion(m):
    """Selection uses pooled out-of-fold ratings, then target Brier. Days are descriptive."""
    return (fmean(m[t]["mae"] for t in xp.TASKS), m["cal"]["new"]["brier"])


def paired(cases, truth, current, reference):
    """Paired employer bootstrap. Negative is a smaller absolute error than the comparator."""
    groups = defaultdict(list)
    for c, y, p, r in zip(cases, truth, current, reference, strict=True):
        groups[c["employer"]].append([abs(p[t]-y[t])-abs(r[t]-y[t]) for t in xp.TASKS])
    totals = [(sum(x for x,_ in rows), sum(x for _,x in rows), len(rows)) for rows in groups.values()]
    def delta(rows):
        w,f,n = map(sum, zip(*rows))
        return w/n, f/n, (w+f)/(2*n)
    rng = random.Random(7)
    samples = [delta(rng.choices(totals, k=len(totals))) for _ in range(2000)]
    return {t: [mean, sorted(col)[49], sorted(col)[1949]]
            for t, mean, col in zip(("work","fit","both"), delta(totals), zip(*samples))}
