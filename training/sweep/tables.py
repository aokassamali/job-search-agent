"""Write the full set of aggregate method and policy measurements to one tidy CSV."""
import csv
import os

from jobagent.pipeline import experiment as xp
from .download import ROOT


def flatten(obj, prefix=""):
    for k, v in obj.items():
        if isinstance(v, dict):
            yield from flatten(v, prefix+k+"_")
        elif isinstance(v, list):
            for i, n in enumerate(v,1):
                yield prefix+k+"_"+str(i), n
        else:
            yield prefix+k, v


def rows(report):
    methods = [("dev","reference",m,r) for m,r in report["baselines"].items()]
    methods.extend((s, name, m, r) for name, model in report["models"].items()
                   for s in ("cv","dev") for m,r in model[s].items())
    for split, model, method, stats in methods:
        for policy, result in stats["policies"].items():
            row = dict(split=split, model=model, method=method, policy=policy)
            row.update(flatten({k:v for k,v in stats.items() if k != "policies"}))
            row.update(flatten(result,"policy_"))
            for category in ("predicted","observed"):
                for tier in ("target","stretch","backup","other"):
                    row.setdefault(f"policy_{category}_{tier}",0)
            yield row


def main():
    os.umask(0o077)
    records = list(rows(xp.read(ROOT/"report.json")))
    columns = list(dict.fromkeys(k for row in records for k in row))
    with (ROOT/"metrics.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(records)
    print(len(records), "aggregate rows")


if __name__ == "__main__":
    main()
