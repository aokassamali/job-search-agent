#!/usr/bin/env python3
"""Compare development shortlist policies on a frozen experiment directory.

Only aggregate results are printed. No network requests, writes or final examples.
"""
import argparse
from collections import Counter, defaultdict
from pathlib import Path
import sys

from gold_v1_replay import BUDGET, check, digest, read_dev

POLICIES = ("empty", "fill", "rank", "base", "mix")


def tier(score, floor):
    """Descriptive policy hypothesis. This does not label application decisions."""
    w, f = score["work"] or 0, score["fit"] or 0
    if w < floor:
        return "other"
    if f >= 7 and w >= 7:
        return "target"
    if f == 6 and w >= 9:
        return "stretch"
    if f >= 8 and w == 6:
        return "backup"
    return "other"


def original(score, floor):
    return (score["fit"] or 0) >= 8 and (score["work"] or 0) >= floor


def select(pool, model, rule):
    """Only model scores, per-job work floors and stable IDs affect selection."""
    def legacy_key(job):
        pred = model[job]
        return (original(pred, pool[job]), pred["fit"] or 0, pred["work"] or 0, digest(job))

    if rule in ("empty", "fill", "rank"):
        order = sorted(pool, key=legacy_key, reverse=True)
        main = [j for j in order if original(model[j], pool[j])]
        sevens = [j for j in order if model[j]["fit"] == 7 and (model[j]["work"] or 0) >= pool[j]]
        return {"empty": main or sevens, "fill": main + sevens, "rank": order}[rule][:BUDGET]
    check(rule in ("base", "mix"), "Unknown policy")
    lanes = defaultdict(list)
    # Work is the first tiebreak within each tier. The snapshot has no posting dates.
    for job in sorted(pool, key=lambda j: (model[j]["work"] or 0, model[j]["fit"] or 0,
                                            digest(j)), reverse=True):
        lanes[tier(model[job], pool[job])].append(job)
    reach = lanes["stretch"][:1] if rule == "mix" else []
    return (lanes["target"] + reach + lanes["backup"][:1])[:BUDGET]


def evaluate(cases, truth, rows):
    days = defaultdict(dict)
    y = {r["job_id"]: r for r in truth}
    model = {r["job_id"]: r for r in rows}
    floors = {c["job_id"]: c["work_floor"] for c in cases}
    check(y.keys() == model.keys() == floors.keys(), "Prediction IDs differ from development IDs.")
    for case in cases:
        days[case["review_day"]][case["job_id"]] = case["work_floor"]
    old = {j for j in y if original(y[j], floors[j])}
    actual = {j: tier(y[j], floors[j]) for j in y}
    metrics, picks = {}, {}
    for rule in POLICIES:
        groups = [select(pool, model, rule) for pool in days.values()]
        chosen = [j for group in groups for j in group]
        picks[rule] = chosen
        m = Counter(actual[j] for j in chosen)
        m.update(cards=len(chosen), empty=sum(not group for group in groups),
                 old=len(old.intersection(chosen)), low=sum(y[j]["fit"] <= 4 for j in chosen))
        check(len(chosen) == len(set(chosen)) and all(len(g) <= BUDGET for g in groups),
              "Duplicate job or budget overflow.")
        metrics[rule] = m
    extras = Counter(actual[j] for j in picks["fill"] if j not in old)
    reaches = Counter(actual[j] for j in picks["mix"] if tier(model[j], floors[j]) == "stretch")
    return metrics, picks, extras, reaches


def describe(counts):
    return ", ".join(f"{n} {k}" for k, n in sorted(counts.items()) if n) or "none"


def run(folder):
    cases, truth, results = read_dev(folder)
    floors = [c["work_floor"] for c in cases]
    olds = sum(original(y, f) for y, f in zip(truth, floors, strict=True))
    actual = Counter(tier(y, f) for y, f in zip(truth, floors, strict=True))
    print(f"Development | {len(cases)} jobs | "
          f"{len(set(c['review_day'] for c in cases))} review days | up to {BUDGET} cards per day")
    print(f"Original positives {olds} | Tier counts across jobs {describe(actual)}")
    print("W/F = work/fit. Target W>=7 F>=7. Stretch W>=9 F=6. Backup W=6 F>=8.")
    print("Tiers keep work floors of 6 core or 8 secondary. Other = outside these tiers.")
    print("empty, fill and rank reproduce the prior replay. rank ignores score gates.")
    print("base = targets then up to one backup. mix = targets, up to one stretch, then one backup.")
    print("Card breakdown uses observed scores. Old = original positives retrieved. Low = observed fit <=4,")
    print("a subset of Other. Stretch indicates a possible application.")
    print("Model       Rule   Cards   Old  Target  Stretch  Backup  Other  Low  Empty days")
    notes = []
    for name, rows in results.items():
        metrics, _, extras, reaches = evaluate(cases, truth, rows)
        for rule, m in metrics.items():
            ratio = f"{m['old']}/{olds}"
            print(f"{name:<11} {rule:<5} {m['cards']:>6} {ratio:>5} {m['target']:>7} "
                  f"{m['stretch']:>8} {m['backup']:>7} {m['other']:>6} {m['low']:>4} {m['empty']:>11}")
        notes.append(f"{name}: old fill extras -> {describe(extras)} | "
                     f"mix stretch suggestions -> {describe(reaches)}")
    print("Aggregate tier changes")
    for note in notes:
        print(note)
    print("Offline score comparison only. No live dates, credential checks, links or outreach.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Frozen development comparison directory")
    try:
        run(parser.parse_args().folder)
    except (OSError, KeyError, IndexError, TypeError, ValueError):
        sys.exit("Stopped. Check the frozen inputs, comparison and prediction checksums.")
