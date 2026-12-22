"""Build sensitive, unlabeled inputs for the training and development splits only."""
import os
from pathlib import Path
from jobagent.pipeline import experiment as xp
from .download import ROOT


def input_directory():
    path = os.environ.get("JOBAGENT_SWEEP_DATA", "").strip()
    if not path:
        raise ValueError("Set JOBAGENT_SWEEP_DATA to the frozen experiment directory.")
    return Path(path)


def snapshot(folder):
    expected = os.environ.get("JOBAGENT_SWEEP_SNAPSHOT", "").strip().lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError("Set JOBAGENT_SWEEP_SNAPSHOT to the independently recorded manifest digest.")
    key = xp.digest(xp.manifest(folder))
    if key != expected:
        raise ValueError("Wrong frozen snapshot")
    return key


def inputs(folder, split):
    if split not in ("train", "dev"):
        raise ValueError("Only train and dev are permitted")
    ctx = xp.load(folder, "context")
    for i, item in enumerate(xp.load(folder, split)):
        for task in xp.TASKS:
            yield f"{split}-{i:03}-{task}", task, xp.prompts(ctx, item, task)[1]["content"]
    if split == "dev":
        p = ctx["profile"]
        for i, q in enumerate(xp.load(folder, "dev-questions")):
            reference = {"requirement": q["quote"], "professional_years": p["professional_experience_years"],
                         "facts": [{"origin": p["origins"].get(k,"Resume"), "fact": v}
                                   for k,v in p["facts"].items()]}
            payload = xp.encoded(reference).decode().replace("<", r"\u003c").replace(">", r"\u003e")
            yield f"dev-{i:03}-support", "support", payload


def bundle(folder):
    snapshot(folder)
    rows = [row for split in ("train", "dev") for row in inputs(folder, split)]
    return {"schema": 1, "rows": rows}


if __name__ == "__main__":
    os.umask(0o077)
    request = bundle(input_directory())
    ROOT.mkdir(mode=0o700,exist_ok=True)
    xp.save(ROOT/"inputs.json",request)
    print("Unlabeled inputs", len(request["rows"]))
