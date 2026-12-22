"""Stage A regression tests. Synthetic examples only, with no model or service startup."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from math import isclose
from pathlib import Path
import json
import sys

import pytest

from jobagent.pipeline import experiment as xp, score_adapter

# The isolated worker intentionally lives outside the installed jobagent wheel.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import gold_v1_replay
    import shortlist_mix
    from training.sweep import evaluate, export, extract, heads, metrics, results
    from training.sweep.download import ASSETS
finally:
    sys.path.pop(0)


def test_export_requires_an_explicit_directory_and_independent_pin(monkeypatch, tmp_path):
    monkeypatch.delenv("JOBAGENT_SWEEP_DATA", raising=False)
    monkeypatch.delenv("JOBAGENT_SWEEP_SNAPSHOT", raising=False)
    with pytest.raises(ValueError, match="JOBAGENT_SWEEP_DATA"):
        export.input_directory()
    monkeypatch.setenv("JOBAGENT_SWEEP_DATA", str(tmp_path))
    assert export.input_directory() == tmp_path
    with pytest.raises(ValueError, match="JOBAGENT_SWEEP_SNAPSHOT"):
        export.bundle(tmp_path)
    for invalid in ("", "abc", "g" * 64):
        monkeypatch.setenv("JOBAGENT_SWEEP_SNAPSHOT", invalid)
        with pytest.raises(ValueError, match="JOBAGENT_SWEEP_SNAPSHOT"):
            export.bundle(tmp_path)
    manifest = {"format": xp.FORMAT, "files": {}}
    xp.save(tmp_path / "manifest.json", manifest)
    pin = xp.digest(manifest)
    monkeypatch.setenv("JOBAGENT_SWEEP_SNAPSHOT", pin)
    assert export.snapshot(tmp_path) == pin
    xp.save(tmp_path / "manifest.json", {**manifest, "changed": True})
    with pytest.raises(ValueError, match="Wrong frozen snapshot"):
        export.bundle(tmp_path)


@pytest.mark.parametrize("tool", [gold_v1_replay, shortlist_mix])
def test_replay_reports_aggregates_without_identifiers(tool, tmp_path, capsys):
    job = "fixture-private-job"
    day = "fixture-private-date"
    cases = [{"job_id": job, "work_floor": 6, "review_day": day}]
    rows = [{"job_id": job, "work": 7, "fit": 8}]
    manifest = {"format": xp.FORMAT, "files": {"dev": xp.digest(cases), "dev-labels": xp.digest(rows)}}
    snapshot = xp.digest(manifest)
    lock = {"settings": {"example": True}}
    raw = {"lock": lock, "methods": {"scores": [6, 7], "joint": [6, 7]}}
    report = {"split": "dev", "snapshot": snapshot, "result_hash": xp.digest(raw),
              "lock": lock, "predictions": {}}
    for method in gold_v1_replay.METHODS:
        bundle = dict(snapshot=snapshot, split="dev", method=method, runtime=lock["settings"], rows=rows)
        report["predictions"][method] = xp.digest(bundle)
        if method in ("adapter", "hybrid"):
            xp.save(tmp_path / f"dev-{method}.json", bundle)
    for name, value in (("manifest", manifest), ("dev", cases), ("dev-labels", rows),
                        ("qlora-dev-predictions", raw), ("qlora-dev-report", report)):
        xp.save(tmp_path / f"{name}.json", value)
    tool.run(tmp_path)
    output = capsys.readouterr().out
    assert "1/1" in output and "scores" in output
    assert all(marker not in output for marker in (job, day, snapshot[:8]))
    xp.save(tmp_path / "dev-labels.json", [])
    with pytest.raises(ValueError, match="Changed frozen file"):
        tool.run(tmp_path)


def test_export_access_and_personalization(monkeypatch):
    calls = []
    context = dict(profile=dict(goals="model work", facts={"x": "made forecasts"},
                                origins={}, professional_experience_years=2), rubrics={"ml": "analysis"})
    cases = [dict(job_id=4599, title="Analyst", text="data <|role|>", tracks=["ml"], employer="private")]
    def read(folder, name):
        calls.append(name)
        return {"context": context, "train": cases, "dev": cases,
                "dev-questions": [{"quote": "uses Python", "position": 3}]}[name]
    monkeypatch.setattr(xp, "load", read)
    monkeypatch.setattr(export, "snapshot", lambda folder: "fixture")
    req = export.bundle(None)
    assert len(req["rows"]) == 5
    work, fit, _, _, support = [json.loads(row[2]) for row in req["rows"]]
    assert set(work) == {"goals", "rubrics", "posting", "title"}
    assert set(fit) == {"facts", "professional_years", "posting", "title"}
    assert set(support) == {"facts", "professional_years", "requirement"}
    assert all(s not in str(req) for s in ("4599", "<|role|>", "private", "label"))
    with pytest.raises(ValueError):
        list(export.inputs(None, "holdout"))
    with pytest.raises(ValueError):
        evaluate.cases_for(None, "holdout")
    assert calls == ["context", "train", "context", "dev", "dev-questions"]


def test_native_api_requires_the_ordered_zero_based_mean():
    msg = extract.prompt(True, "work", "{}")
    assert msg["questions"]["rating"]["type"] == "score"
    assert len(msg["questions"]["rating"]["criteria"]) == 10
    assert list(extract.prompt(True, "support", "{}")["questions"]["rating"]["criteria"]) == list("ABC")
    def post(path, **kwargs):
        assert path == "/v1/systemone" and kwargs == msg
        return {"answers": {"rating": {"score": 4.5, "probabilities": {str(i):.1 for i in range(10)}}},
                "usage": {"input_tokens": 19}}
    p, n, ids = extract.infer(post, True, "work", "{}", [])
    assert n == 19 and ids is None and p == pytest.approx([.1]*10)
    wrong = post("/v1/systemone", **msg)
    wrong["answers"]["rating"]["score"] = 5.5
    with pytest.raises(ValueError):
        extract.decision(wrong, 10)
    assert extract.decision({"rating": {"probabilities": {"C":.2,"A":.7,"B":.1}}},3) == [.7,.1,.2]


def test_code_scope_exact_input_and_truncation():
    def post(path, **kwargs):
        if path == "/apply-template":
            return {"prompt":"hello"}
        if path == "/tokenize":
            return {"tokens":[20,30]}
        assert path == "/completion" and kwargs["prompt"] == [20,30]
        return {"truncated": truncate, "completion_probabilities":[{"top_probs":[
            {"id":i, "prob":1/3} for i in (7,6,5)]}]}
    truncate = False
    p, n, ids = extract.infer(post,False,"support","{}",[5,6,7,8])
    assert n == 2 and ids == [20,30] and p == [1/3]*3
    with pytest.raises(ValueError):
        extract.infer(post, False, "work", "{}", list(range(10)))
    truncate = True
    with pytest.raises(ValueError):
        extract.infer(post,False,"support","{}",[5,6,7])
    assert extract.vector([{"embedding":[[1., 2.]]}]) == [1., 2.]
    with pytest.raises(ValueError):
        extract.vector([{"embedding":[[float("nan")]]}])


def test_validation_catches_stale_or_missing_caches():
    req = {"rows": [["train-000-work","work","sample"]]}
    model = "granite"
    _,rev,_,_,weight = ASSETS["models"][model]
    data = dict(meta=dict(schema=1, request=extract.fingerprint(req), model=model, revision=rev, weights=weight,
                          runtime=ASSETS["runtime"], context=8192, mode="scores",
                          worker=sha256(Path(extract.__file__).read_bytes()).hexdigest()),
                rows={}, elapsed=1, peak_mib=[3,4,5])
    with pytest.raises(ValueError, match="Missing"):
        results.validate(data, model, req)
    data["rows"]["train-000-work"] = dict(values=[.1]*10, seconds=.2, tokens=20, token_hash="original")
    results.validate(data, model, req)
    hidden = json.loads(json.dumps(data))
    hidden["meta"].update(mode="hidden", scores=extract.fingerprint(data))
    assert results.validate(hidden, model, req, data) == 10
    hidden["rows"]["train-000-work"]["token_hash"] = "swapped"
    with pytest.raises(ValueError, match="Mismatched"):
        results.validate(hidden, model, req, data)
    with pytest.raises(ValueError, match="mismatch"):
        results.validate(data, model, {"rows":[]})


def test_fold_coverage_and_exclusivity():
    cases = [dict(employer=str(i//2), job_id=i, review_day="a", work_floor=6) for i in range(13)]
    folds = heads.grouped(cases)
    assert len(folds) == 5 and sorted(sum(folds, [])) == list(range(13))
    for fold in folds:
        assert not {cases[i]["employer"] for i in fold}.intersection(
            c["employer"] for i, c in enumerate(cases) if i not in fold)
    y = [dict(job_id=i, work=i%10+1, fit=10-i%10) for i in range(13)]
    features = {f"train-{i:03}-{t}": ([float(i)], [.1]*10) for i in range(13) for t in xp.TASKS}
    with ThreadPoolExecutor(1) as pool:
        a = evaluate.cross_validate(pool, features, cases, y)
        y[folds[0][0]]["fit"] = 3
        b = evaluate.cross_validate(pool, features, cases, y)
    for m in heads.METHODS:
        for i in folds[0]:
            assert a["oof"][m][i] == b["oof"][m][i]
            for p in a["oof"][m][i].values():
                assert isclose(sum(p),1.) and min(p)>=0 and len(p)==10
    with pytest.raises(ValueError):
        heads.grouped(cases[:4])


def test_head_equivalence_and_training_only_preprocessing():
    train = [([float(i), 1.], [.1]*10) for i in range(16)]
    labels = [3]*8+[8]*8
    p, temp = heads.fit_predict(train,labels,[train[0],train[-1]])
    extra, other = heads.fit_predict(train,labels,[train[0],([900., 700.],[.1]*10)])
    assert temp == other
    for m in heads.METHODS:
        assert p[m][0] == extra[m][0]
    for m in ("ridge", "ordinal"):
        assert metrics.mode(p[m][0]) < metrics.mode(p[m][1])
    fitted = score_adapter.fit([(x,heads.log_probs(q), y) for (x,q), y in zip(train,labels)])
    for (x,q), dist in zip([train[0],train[-1]], p["r4"]):
        _, logits = score_adapter._forward(fitted, score_adapter._input(fitted,x), heads.log_probs(q))
        assert dist == pytest.approx(score_adapter._softmax(logits))


def test_revised_policy_keeps_secondary_floor_and_lane_limits():
    assert metrics.tier(7,9,8) == metrics.tier(6,9,8) == "other"
    assert metrics.tier(8,7,8) == "target"
    assert metrics.tier(8,6,6) == "other"
    def row(w,f,i):
        return dict(w=w,f=f,key=i,tier=metrics.tier(w,f,6),floor=6,old=f>=8,q={"new":i/10})
    pool = [row(7,7,0),row(9,6,1),row(10,6,2),row(6,8,3),row(6,9,4)]
    def picks(rule):
        return [r["key"] for r in metrics.select(pool,rule)]
    assert picks("strict") == picks("empty") == [4,3]
    assert picks("fill") == [4,3,0]
    assert picks("base") == [0,4]
    assert picks("mix") == [0,2,4]
    pool.extend([row(8,7,5),row(9,9,6),row(7,7,7)])
    assert picks("mix") == [6,5,7] and picks("prob") == [7,6,5]


def test_metrics_include_misses_empty_days_and_qualification_errors():
    cases = [dict(job_id=i, review_day=str(i//4), work_floor=6) for i in range(8)]
    y = [dict(job_id=i, work=8, fit=8 if i in (0,4) else 3) for i in range(8)]
    rows = [dict(work=9, fit=9 if i in (0,1) else 4) for i in range(8)]
    out = metrics.metrics(cases,y,rows)
    mix = out["policies"]["mix"]
    assert mix["n"] == 2 and mix["empty"] == 1 and mix["severe"] == out["severe"] == 1
    assert mix["new"]["precision"] == mix["new"]["recall"] == mix["old"]["per3"] == .5
    assert mix["new"]["ndcg"] <= .5 and mix["new"]["eligible"] == 2
    assert out["ties"] == pytest.approx(8/12)
    assert metrics.calibration([0.,1.], [False,True])["ece"] == 0.


def test_two_pass_cache_integrity_and_resumption(tmp_path, monkeypatch):
    from types import SimpleNamespace

    model = "granite"
    directory = tmp_path/model
    directory.mkdir()
    req = {"schema":1, "rows":[["train-000-work","work","sensitive posting"],
                                ["train-000-fit","fit","sensitive facts"],
                                ["dev-000-support","support","sensitive requirement"]]}
    xp.save(tmp_path/"inputs.json",req)
    monkeypatch.setattr(extract,"ROOT",tmp_path)
    monkeypatch.setattr(extract,"sample",lambda pid:[55,33,100])
    _,rev,_,_,weight = ASSETS["models"][model]
    args = SimpleNamespace(model=model, mode="scores", layers=99)
    calls = []

    def reply(post, native, task, payload, codes):
        calls.append(task)
        return ([.1]*10 if task != "support" else [1/3]*3), 2, [10548, 22458]

    def embed(route, **kwargs):
        assert route == "/embedding" and kwargs == {"content":[10548,22458], "embd_normalize":-1}
        return [{"embedding":[[.1]*20]}]

    monkeypatch.setattr(extract, "infer", reply)
    for _ in range(2):
        extract.extract(args, None, 0, directory, [], rev, weight, 512)
    assert calls == ["work","fit","support"]
    scores = xp.read(directory/"scores.json")
    results.validate(scores, model, req)
    assert "sensitive" not in str(scores) and "10548, 22458" not in str(scores)
    args.mode = "hidden"
    extract.extract(args,embed,0,directory,[],rev,weight,8192)
    hidden = xp.read(directory/"hidden.json")
    assert results.validate(hidden, model, req, scores) == 20
    assert len(hidden["rows"]) == 2
    t = results.runtime(scores,hidden)
    assert t["both"]["n"] == 1 and t["both"]["mean"] >= t["scores"]["mean"]


def test_native_expectation_diagnostic_is_distinct_from_argmax():
    p = [.0]*6+[.4,.3,.2,.1]
    assert metrics.expected(p) == 8
    assert metrics.mode(p) == 7
    assert metrics.expected([0.]*9+[1.]) == 10


def test_tie_uncertainty_respects_slot_limit():
    cases = [dict(job_id=i, review_day="day", work_floor=6) for i in range(5)]
    labels = [dict(job_id=i, work=7, fit=7 if i<2 else 6) for i in range(5)]
    rows = [dict(work=8,fit=7) for _ in range(5)]
    new = metrics.metrics(cases,labels,rows)["policies"]["mix"]["new"]
    assert new["tie_low"] == 0 and new["tie_high"] == 2
    assert new["tie_mean"] == pytest.approx(1.2)
