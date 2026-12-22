"""Validate caches before fitting. Only the evaluation environment needs labels."""
from hashlib import sha256
import math
from pathlib import Path
from statistics import fmean, median

from jobagent.pipeline import benchmark, experiment as xp, qlora
from .download import ASSETS, ROOT
from .export import bundle, snapshot
from .extract import CONTEXT, dist, fingerprint
from .heads import representation
from .metrics import mode

RETURNS = ROOT / "returns"


def validate(data, model, request, scores=None):
    """Check provenance, exact row coverage and finite, aligned outputs before any fit."""
    hidden = scores is not None
    meta, rows = data["meta"], data["rows"]
    _, rev, _, _, weight = ASSETS["models"][model]
    required = dict(schema=1, request=fingerprint(request), model=model, revision=rev, weights=weight,
                    runtime=ASSETS["runtime"], context=CONTEXT, mode="hidden" if hidden else "scores",
                    worker=sha256(Path(__file__).with_name("extract.py").read_bytes()).hexdigest())
    if hidden:
        required["scores"] = fingerprint(scores)
    if any(meta.get(k) != v for k, v in required.items()):
        raise ValueError("Cache, configuration or worker mismatch")
    keys = {k: t for k, t, _ in request["rows"] if not (hidden and t == "support")}
    if len(rows) != len(keys) or rows.keys() != keys.keys():
        raise ValueError("Missing or extra predictions")
    width = None
    for k, task in keys.items():
        r = rows[k]
        values = r["values"]
        if not (0 < r["seconds"] < 300 and 0 < r["tokens"] < CONTEXT):
            raise ValueError("Invalid runtime or context length")
        if hidden:
            paired = scores["rows"][k]
            if paired["tokens"] != r["tokens"] or paired["token_hash"] != r["token_hash"]:
                raise ValueError("Mismatched inputs")
            width = width or len(values)
            if (width < 10 or len(values) != width or not all(map(math.isfinite, values))
                    or not any(values)):
                raise ValueError("Invalid representation")
        else:
            dist(values, 3 if task == "support" else 10)
    if len(data["peak_mib"]) != 3 or min(data["peak_mib"]) <= 0 or data["elapsed"] <= 0:
        raise ValueError("Missing resource measurements")
    return width


def runtime(scores, hidden=None):
    rows = scores["rows"]
    keys = [k.removesuffix("-work") for k in rows if k.endswith("-work")]
    def stats(inputs):
        values = sorted(sum(p["rows"][k+"-"+t]["seconds"] for p in inputs for t in xp.TASKS) for k in keys)
        return dict(n=len(keys), mean=fmean(values), p50=median(values),
                    p95=values[math.ceil(.95*len(keys))-1],
                    peak=list(map(max, zip(*(p["peak_mib"] for p in inputs)))),
                    max_tokens=max(r["tokens"] for r in rows.values()),
                    elapsed=sum(p["elapsed"] for p in inputs),
                    support=fmean(v["seconds"] for k, v in rows.items() if k.endswith("-support")))
    result = {"scores": stats([scores])}
    if hidden:
        result["hidden"] = stats([hidden])
        result["both"] = stats([scores, hidden])
    return result


def read_passes(folder, model, cache=RETURNS):
    request = bundle(folder)
    path = cache/model
    scores = xp.read(path/"scores.json")
    validate(scores, model, request)
    hidden = None
    width = 10
    if model != "nemotron":
        hidden = xp.read(path/"hidden.json")
        width = validate(hidden, model, request, scores)
    features = {}
    support = []
    for key, task, _ in request["rows"]:
        p = scores["rows"][key]["values"]
        if task == "support":
            support.append(mode(p)-1)
            continue
        x = hidden["rows"][key]["values"] if hidden else representation(p)
        features[key] = (x, p)
    times = runtime(scores, hidden)
    info = dict(width=width, runtime=times, inputs=fingerprint(request),
                passes=[dict(digest=fingerprint(p), **p["meta"]) for p in (scores, hidden) if p])
    return features, support, info


def baselines(folder, train, cases):
    """Reconstruct the benchmark's exact row payloads. Refuse unmatched history."""
    report = xp.read(folder/"qlora-dev-report.json")
    raw = xp.read(folder/"qlora-dev-predictions.json")
    if (report["split"] != "dev" or report["snapshot"] != snapshot(folder)
            or xp.digest(raw) != report["result_hash"] or raw["lock"] != report["lock"]):
        raise ValueError("Wrong historical results")
    bundles = {name: xp.read(folder/f"dev-{name}.json") for name in xp.METHODS}
    bundles["bm25"] = xp.predictions(folder, "dev", "bm25", benchmark.lexical(folder, train, cases),
                                     {"neighbors": 5})
    for name in qlora.WORKERS:
        v = raw["methods"][name]
        rows = [{"job_id": c["job_id"], "work": v[2*i]+1, "fit": v[2*i+1]+1}
                for i,c in enumerate(cases)]
        bundles[name] = xp.predictions(folder, "dev", name, rows, raw["lock"]["settings"])
    for name, obj in bundles.items():
        if (obj != xp.predictions(folder, "dev", name, obj["rows"], obj["runtime"])
                or xp.digest(obj) != report["predictions"][name]):
            raise ValueError(f"Cannot reproduce historical {name}")
    return {k: v["rows"] for k,v in bundles.items()}, report


def support_metrics(folder, codes):
    questions, answers = (xp.load(folder, f"dev-{n}") for n in ("questions", "answers"))
    output = {qlora.question_key(q)+"/support": c for q,c in zip(questions, codes, strict=True)}
    if any(a["fact"] for a in answers):
        raise ValueError("This pass does not score linked evidence")
    return benchmark.semantic(questions, answers, {}, output)
