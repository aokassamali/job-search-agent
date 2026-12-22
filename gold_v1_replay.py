#!/usr/bin/env python3
"""Replay saved development-only shortlist policies without printing individual records.

Pass a frozen experiment directory containing the manifest and completed development
comparison. No network, database, model, training split or final examples are used.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import sys

BUDGET = 3
METHODS = ("hybrid", "adapter", "scores", "joint")
POLICIES = ("strict", "empty", "fill", "rank")


def digest(obj):
    data = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()
    return sha256(data).hexdigest()


def check(ok, message):
    if not ok:
        raise ValueError(message)


def read_dev(folder):
    def read(name):
        return json.loads((folder / (name + ".json")).read_bytes())

    manifest = read("manifest")
    snapshot = digest(manifest)
    report = read("qlora-dev-report")
    raw = read("qlora-dev-predictions")
    check(report["split"] == "dev" and report["snapshot"] == snapshot,
          "Development report and snapshot do not match.")
    check(digest(raw) == report["result_hash"] and raw["lock"] == report["lock"],
          "Worker results differ from the saved development report.")
    cases, truth = read("dev"), read("dev-labels")
    for name, obj in (("dev", cases), ("dev-labels", truth)):
        check(manifest["files"][name] == digest(obj), "Changed frozen file " + name)
    ids = [c["job_id"] for c in cases]
    check(ids and len(set(ids)) == len(ids) and ids == [y["job_id"] for y in truth],
          "Development cases and ratings must line up exactly.")
    check(all(c.get("review_day") and c["work_floor"] in (6, 8) for c in cases),
          "Expected review days and 6/8 work floors.")
    results = {}
    for method in METHODS:
        if method in ("hybrid", "adapter"):
            bundle = read("dev-" + method)
        else:
            # The v1 worker receives adjacent work,fit choices before support tasks.
            # Rebuild and hash the exact per-job payload used by the benchmark.
            choices = raw["methods"][method]
            rows = [{"job_id": job, "work": choices[2*i] + 1, "fit": choices[2*i+1] + 1}
                    for i, job in enumerate(ids)]
            bundle = dict(snapshot=snapshot, split="dev", method=method,
                          runtime=raw["lock"]["settings"], rows=rows)
        check(digest(bundle) == report["predictions"][method]
              and bundle["snapshot"] == snapshot and bundle["split"] == "dev"
              and [r["job_id"] for r in bundle["rows"]] == ids,
              "Cannot reproduce the saved prediction checksum for " + method)
        results[method] = bundle["rows"]
    return cases, truth, results


def rank_day(day, policy):
    # A row is (benchmark rank key, human positive, predicted work passes).
    # Human labels never enter ordering or selection.
    main = [r for r in day if r[0][0]]
    stretch = [r for r in day if r[2] and r[0][1] == 7]
    pool = {"strict": main, "empty": main or stretch,
            "fill": main + stretch, "rank": day}[policy]
    return sorted(pool, key=lambda r: r[0], reverse=True)


def tie_bounds(pool, cap=BUDGET):
    """Min, expected and max true hits when an equal-score group straddles the cut."""
    if len(pool) <= cap:
        hits = sum(r[1] for r in pool)
        return hits, float(hits), hits
    edge = pool[cap-1][0][:3]
    above = [r for r in pool if r[0][:3] > edge]
    ties = [r for r in pool if r[0][:3] == edge]
    certain = sum(r[1] for r in above)
    good = sum(r[1] for r in ties)
    room = cap - len(above)
    return (certain + max(0, room - (len(ties) - good)),
            certain + room * good / len(ties),
            certain + min(room, good))


def evaluate(cases, truth, scores):
    days = defaultdict(list)
    for c, y, p in zip(cases, truth, scores, strict=True):
        floor = c["work_floor"]
        actual = y["fit"] >= 8 and y["work"] >= floor
        fit, work = p["fit"] or 0, p["work"] or 0
        key = (fit >= 8 and work >= floor, fit, work, digest(c["job_id"]))
        days[c["review_day"]].append((key, actual, work >= floor))
    n = sum(r[1] for day in days.values() for r in day)
    out, misses = {}, Counter()
    for policy in POLICIES:
        count = Counter()
        for day in days.values():
            pool = rank_day(day, policy)
            selected = pool[:BUDGET]
            low, expected, high = tie_bounds(pool)
            count.update(cards=len(selected), found=sum(r[1] for r in selected),
                         low=low, mean=expected, high=high,
                         empty=int(not selected), targets=sum(r[1] for r in day))
            if policy == "fill":
                for r in day:
                    if r[1] and r not in selected:
                        reason = ("below work and fit <7" if not r[2] and r[0][1] < 7
                                  else "below work" if not r[2] else "fit <7" if r[0][1] < 7
                                  else "outside top 3")
                        misses[reason] += 1
        count["extra"] = count["cards"] - count["found"]
        out[policy] = count
    check(sum(misses.values()) == n - out["fill"]["found"], "Miss accounting mismatch.")
    return out, misses


def run(folder):
    cases, truth, results = read_dev(folder)
    print(f"Development only | {len(cases)} jobs | "
          f"{len(set(c['review_day'] for c in cases))} review days | up to 3 per day")
    print("Targets require fit >=8 and the applicable work floor.")
    print("strict = both scores pass.  empty = add 7s only on days without a main pick.")
    print("fill = add work-qualified 7s in unused slots.  rank = top 3 without score gates.")
    print("Only rank can include below-work jobs. Extra means outside the target.")
    print("Ties show worst / expected / best hits under random order within score ties.")
    print("Model       Rule    Found  Extra  Cards  Precision  Empty days    Ties")
    misses = {}
    for name, scores in results.items():
        policies, misses[name] = evaluate(cases, truth, scores)
        for policy, m in policies.items():
            found = str(m["found"]) + "/" + str(m["targets"])
            prec = f"{m['found']/m['cards']:.0%}" if m["cards"] else "n/a"
            print(f"{name:<11} {policy:<6} {found:>6} {m['extra']:>6} {m['cards']:>6} "
                  f"{prec:>10} {m['empty']:>11}    {m['low']}/{m['mean']:.2f}/{m['high']}")
    for name, reasons in misses.items():
        print(name + " fill misses | " + (", ".join(f"{k} {v}" for k, v in reasons.items()) or "none"))
    print("Score rules only. No freshness, eligibility, gap text, link checks or live queue replay.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Frozen development comparison directory")
    try:
        run(parser.parse_args().folder)
    except (OSError, KeyError, IndexError, TypeError, ValueError):
        sys.exit("Stopped. Check the frozen inputs, comparison and prediction checksums.")
