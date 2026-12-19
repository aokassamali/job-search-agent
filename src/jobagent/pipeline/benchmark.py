"""Paired comparison of frozen model predictions and a train-only lexical baseline."""
from collections import defaultdict
from math import floor, log2
import random

from jobagent.pipeline import annotations, experiment as xp
from jobagent.pipeline.matching import EvidenceIndex
from jobagent.pipeline.qlora import _order, question_key, removals


def ratio(a, b):
    return round(a/b, 4) if b else None


def lexical(folder, train, cases):
    # Five nearest training postings by BM25. No neighbors => training mean.
    labels = {r["job_id"]: r for r in xp.load(folder, "train-labels")}
    index = EvidenceIndex({r["job_id"]: r["title"]+" "+r["text"] for r in train})
    rows = []
    for case in cases:
        nearest = list(index.retrieve(case["title"]+" "+case["text"]))[:5] or list(index.documents)
        scores = {t: floor(0.5 + sum(labels[i][t] for i in nearest)/len(nearest)) for t in xp.TASKS}
        rows.append({"job_id": case["job_id"], **scores})
    return rows


def ranking(cases, labels, scores, fit_floor):
    """Binary gain and fixed ties on fully labeled review days, never selected Discord picks."""
    days = defaultdict(list)
    for case, truth, pred in zip(cases, labels, scores, strict=True):
        if not case.get("review_day"):
            continue
        def clears(row):
            return (row["fit"] or 0) >= fit_floor and (row["work"] or 0) >= case["work_floor"]
        key = (clears(pred), pred["fit"] or 0, pred["work"] or 0, xp.digest(case["job_id"]))
        days[case["review_day"]].append((key, int(clears(truth))))
    def dcg(values):
        return sum(gain/log2(rank+2) for rank, gain in enumerate(values[:3]))
    values = []
    for group in days.values():
        ideal = dcg(sorted((g for _, g in group), reverse=True))
        if len(group) > 3 and ideal:
            values.append(dcg([g for _, g in sorted(group, reverse=True)])/ideal)
    return {"ndcg_3": ratio(sum(values), len(values)), "days": len(values), "excluded_days": len(days)-len(values)}


def semantic(questions, answers, facts, output):
    confusion = [[0]*3 for _ in range(3)]
    links = hits = removed = weaker = changed = 0
    for q, a in zip(questions, answers, strict=True):
        key = question_key(q)
        if key != question_key(a):
            raise ValueError("Question and label mismatch.")
        truth = annotations.ANSWERS.index(a["answer"])
        pred = output[key+"/support"]
        confusion[truth][pred] += 1
        if a["fact"]:
            links += 1
            hits += _order(facts, key)[output[key+"/evidence"]] == a["fact"]
            pair = removals(facts, q["quote"])
            # Only evaluate deletion when the owner actually linked the removed fact.
            if pair and pair[0] == a["fact"] and truth == 0:
                removed += 1
                weaker += output[key+"/remove"] > pred
                changed += output[key+"/control"] != pred
    by_class = {}
    for i, name in enumerate(annotations.ANSWERS):
        count = sum(confusion[i])
        denom = count + sum(r[i] for r in confusion)
        by_class[name] = {"n": count, "f1": ratio(2*confusion[i][i], denom)}
    # A missing class makes a three-class macro average uninterpretable.
    macro = (ratio(sum(m["f1"] for m in by_class.values()), 3)
             if all(m["n"] for m in by_class.values()) else None)
    return {"macro_f1": macro, "classes": by_class, "confusion": confusion,
            "false_support": confusion[1][0]+confusion[2][0], "missing_as_supported": confusion[2][0],
            "correct_links": hits, "links": links, "evidence_accuracy": ratio(hits, links),
            "deletion": {"n": removed, "support_weakened": weaker, "control_changed": changed}}


def paired_uncertainty(cases, labels, before, after):
    # Resample whole employers together, keeping each job's paired error difference.
    by_company = defaultdict(list)
    for c, y, a, b in zip(cases, labels, before, after, strict=True):
        by_company[c["employer"]].append(abs(b["fit"]-y["fit"]) - abs(a["fit"]-y["fit"]))
    groups = [(sum(d), len(d)) for d in by_company.values()]
    rng = random.Random(7)
    interval = None
    if len(groups) >= 2:
        means = []
        for _ in range(1000):
            errors, counts = zip(*rng.choices(groups, k=len(groups)))
            means.append(ratio(sum(errors), sum(counts)))
        means.sort()
        interval = [means[24], means[974]]
    return {"employers": len(groups), "delta": ratio(sum(d for d, _ in groups), len(cases)),
            "paired_employer_bootstrap_95": interval}


def benchmark(folder, split, train, outputs, lock, allow_local):
    context = xp.load(folder, "context")
    cases = xp.load(folder, split)
    labels = xp.load(folder, split+"-labels")
    questions = xp.load(folder, split+"-questions")
    answers = xp.load(folder, split+"-answers")
    facts = context["profile"]["facts"]
    additional = {"bm25": (lexical(folder, train, cases), {"neighbors": 5})}
    for name, result in outputs.items():
        rows = [{"job_id": c["job_id"], **{t: result[f"{c['job_id']}/{t}"]+1 for t in xp.TASKS}} for c in cases]
        additional[name] = (rows, lock["settings"])
    include_local = allow_local and all((folder/f"{split}-{m}.json").exists() for m in xp.METHODS)
    report = xp.compare(folder, split, additional=additional, include_local=include_local)
    report["training_jobs"] = len(train)
    report["requirements"] = len(questions)
    report["positive_fit"] = sum(r["fit"] >= 8 for r in labels)
    report["joint_minus_nf4_fit_mae"] = paired_uncertainty(
        cases, labels, additional["nf4"][0], additional["joint"][0])
    for method, metrics in report["methods"].items():
        rows = additional[method][0] if method in additional else xp.read(folder/f"{split}-{method}.json")["rows"]
        metrics["ranking"] = ranking(cases, labels, rows, context["fit_floor"])
        if method in outputs:
            metrics["support"] = semantic(questions, answers, facts, outputs[method])
    return report
