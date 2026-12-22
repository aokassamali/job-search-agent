"""Fit employer-grouped Stage A heads, then score the locked development predictions."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import os
from statistics import fmean
import time

from jobagent.pipeline import experiment as xp
from .download import ASSETS, ROOT
from .export import input_directory, snapshot
from .heads import METHODS, fit_predict, grouped
from .metrics import criterion, expected, metrics, mode, paired
from .results import baselines, read_passes, support_metrics

MODELS = tuple(ASSETS["models"])


def cases_for(folder, split):
    if split not in ("train", "dev"):
        raise ValueError("Only train and dev are permitted")
    cases = xp.load(folder, split)
    labels = xp.load(folder, split+"-labels")
    if ([c["job_id"] for c in cases] != [y["job_id"] for y in labels]
            or len(set(c["job_id"] for c in cases)) != len(cases)):
        raise ValueError("Rating alignment failure")
    return cases, labels


def predict(executor, features, labels, train, test, split):
    def feature(i, task, partition):
        return features[f"{partition}-{i:03}-{task}"]
    futures = {t: executor.submit(fit_predict, [feature(i, t, "train") for i in train],
                                  [labels[i][t] for i in train], [feature(i,t,split) for i in test])
               for t in xp.TASKS}
    return futures


def modes(probs):
    return [{t: mode(row[t]) for t in xp.TASKS} for row in probs]


def mean_diagnostic(cases, labels, probs):
    """Compare native expected rating and argmax without changing selection."""
    pred = [{t: expected(row[t]) for t in xp.TASKS} for row in probs]
    return metrics(cases, labels, pred, probs)


def complete(futures):
    results = {t: f.result() for t,f in futures.items()}
    by_method = {m: [dict(zip(xp.TASKS, pair)) for pair in
                     zip(*(results[t][0][m] for t in xp.TASKS), strict=True)] for m in METHODS}
    return by_method, {t: results[t][1] for t in xp.TASKS}


def cross_validate(executor, features, cases, labels):
    folds = grouped(cases)
    n = len(cases)
    oof = {m: [None]*n for m in METHODS}
    jobs = []
    for held in folds:
        seen = sorted(set(range(n)).difference(held))
        jobs.append(predict(executor, features, labels, seen, held, "train"))
    logs = []
    for j, (held, futures) in enumerate(zip(folds, jobs, strict=True), 1):
        preds, temp = complete(futures)
        logs.append(dict(jobs=len(held), employers=len({cases[i]["employer"] for i in held}),
                         temp=temp, indices=held))
        for name, rows in preds.items():
            for i, p in zip(held, rows, strict=True):
                if oof[name][i] is not None:
                    raise ValueError("Employer split reused")
                oof[name][i] = p
        print("Fold", j, "held out", len(held), flush=True)
    if any(None in rows for rows in oof.values()):
        raise ValueError("Incomplete CV")
    summary = {m: metrics(cases, labels, modes(p), p) for m,p in oof.items()}
    winner = min(METHODS, key=lambda m: criterion(summary[m]))
    return dict(folds=logs, cv=summary, winner=winner, oof=oof)


def fit_model(folder, model, workers=5):
    snapshot(folder)
    start = time.monotonic()
    train, labels = cases_for(folder, "train")
    dev = xp.load(folder, "dev")
    if {c["employer"] for c in train}.intersection(c["employer"] for c in dev):
        raise ValueError("Employer overlap")
    features, support, info = read_passes(folder, model)
    print(model, "validated", len(features), "ratings and", len(support), "support rows, width",
          info["width"], flush=True)
    with ProcessPoolExecutor(max_workers=workers) as executor:
        result = cross_validate(executor, features, train, labels)
        print("Training-fold selection", model, result["winner"], flush=True)
        dev_preds, temp = complete(predict(executor, features, labels, range(len(train)),
                                           range(len(dev)), "dev"))
    result.update(model=model, snapshot=snapshot(folder), info=info, dev=dev_preds, support=support,
                  temp=temp, fit_seconds=time.monotonic()-start)
    xp.save(ROOT/f"{model}-fit.json", result)
    print("Saved", model, round(result["fit_seconds"],1), "s", flush=True)


def partition(cases, labels):
    return dict(n=len(cases), groups=len(set(c["employer"] for c in cases)),
                days=sorted(Counter(c["review_day"] for c in cases).values()),
                floors=Counter(c["work_floor"] for c in cases), actual=metrics(cases, labels, labels))


def compare(folder, models):
    run = snapshot(folder)
    train, ytrain = cases_for(folder, "train")
    selected = {}
    fitted = {}
    for name in models:
        obj = xp.read(ROOT/f"{name}-fit.json")
        if (obj["snapshot"] != run or obj["model"] != name
                or obj["info"] != read_passes(folder, name)[2]):
            raise ValueError("Fit provenance mismatch")
        obj["cv"] = {m: metrics(train, ytrain, modes(p), p) for m,p in obj["oof"].items()}
        if obj["winner"] != min(METHODS, key=lambda m: criterion(obj["cv"][m])):
            raise ValueError("Selection does not reproduce")
        fitted[name] = obj
        selected[name] = obj["winner"]
    top = min(models, key=lambda m: criterion(fitted[m]["cv"][selected[m]]))
    cases, y = cases_for(folder, "dev")
    saved, old = baselines(folder, train, cases)
    ref = saved["adapter"]
    full = {m: metrics(cases, y, rows) for m,rows in saved.items()}
    same = {t: [i for i in range(len(cases)) if all(v[i][t] is not None for v in saved.values())]
            for t in xp.TASKS}

    def errors(rows):
        return {t: fmean(abs(rows[i][t]-y[i][t]) for i in same[t]) for t in xp.TASKS}

    common = {m: errors(rows) for m,rows in saved.items()}
    for m in saved:
        before = old["methods"][m]
        if (any(round(common[m][t],3) != before[t]["mae"] for t in xp.TASKS)
                or round(full[m]["policies"]["rank"]["old"]["ndcg"],4) != before["ranking"]["ndcg_3"]):
            raise ValueError("Historical comparison drift")
    support = {m: info["support"] for m,info in old["methods"].items() if "support" in info}
    candidates = {}
    for name, obj in fitted.items():
        dev_metrics = {}
        for method in METHODS:
            probs = obj["dev"][method]
            pred = modes(probs)
            dev_metrics[method] = metrics(cases, y, pred, probs)
            common[f"{name}/{method}"] = errors(pred)
        obj["cv"]["mean"] = mean_diagnostic(train, ytrain, obj["oof"]["raw"])
        dev_metrics["mean"] = mean_diagnostic(cases, y, obj["dev"]["raw"])
        winner = obj["winner"]
        delta = paired(cases, y, modes(obj["dev"][winner]), ref)
        raw_delta = paired(train, ytrain, modes(obj["oof"][winner]), modes(obj["oof"]["raw"]))
        best = fitted[top]
        cv_delta = paired(train, ytrain, modes(obj["oof"][winner]), modes(best["oof"][best["winner"]]))
        candidates[name] = dict(**{k: obj[k] for k in ("winner","cv","info","temp","folds","fit_seconds")},
                                dev=dev_metrics, delta=delta, raw_delta=raw_delta, cv_delta=cv_delta)
        support[name] = support_metrics(folder, obj["support"])
    return dict(snapshot=run, train=partition(train, ytrain), dev=partition(cases, y),
                baselines=full, support=support, models=candidates, common=common,
                paired={t:len(v) for t,v in same.items()}, top=top)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("verify", "fit", "compare"))
    parser.add_argument("models", nargs="*", default=MODELS)
    parser.add_argument("--workers", default=5, type=int)
    args = parser.parse_args()
    if not args.models or set(args.models) - set(MODELS):
        parser.error("Choose one or more of "+", ".join(MODELS))
    folder = input_directory()
    if args.action == "compare":
        result = compare(folder, args.models)
        xp.save(ROOT/"report.json", result)
        for m, row in result["models"].items():
            w = row["winner"]
            print(m, w, "CV", criterion(row["cv"][w]), "dev", criterion(row["dev"][w]))
        print("Grouped CV winner", result["top"])
    else:
        for name in args.models:
            if args.action == "verify":
                x, support, info = read_passes(folder, name)
                print(name, len(x), len(support), info["width"], info["runtime"])
            else:
                fit_model(folder, name, args.workers)


if __name__ == "__main__":
    main()
