"""Fictional, separate employers. No local server, GPU, network or owner's files."""
import json
from copy import deepcopy
from pathlib import Path

import pytest

from jobagent.cli import main
from jobagent.db import connect_db
from jobagent.pipeline import annotations, benchmark, experiment as xp, qlora
from test_experiment import run_data


def worker(request):
    weights = {key: "a"*64 for key in ("adapter_config.json", "adapter_model.safetensors")}
    lock = request.get("lock", {"settings": {"fixture": True}, "request": xp.digest(request),
                               "weights": {"scores": weights, "joint": weights}})
    return {"request": xp.digest(request), "lock": lock, "training": {}, "seconds": {}, "device": "fixture",
            "methods": {m: [0 if q["task"] not in xp.TASKS else 7 for q in request["eval"]]
                        for m in qlora.WORKERS}}


@pytest.fixture
def annotated(run_data):
    db, folder, args, name, opts = run_data
    sample = json.loads(Path(opts[-1]).read_text())
    with connect_db(db) as conn:
        for key, post in conn.execute("SELECT job_id,snapshot FROM blind_reviews"):
            quote = json.loads(post)["raw_text"].splitlines()[-1]
            conn.execute("""INSERT INTO review_checks(job_id,position,requirement,kind,answer,fact_hash)
                VALUES (?,1,?,'preferred','supported',?)""",
                (key, quote, annotations.signature(sample["bullets"][0]["text"])))
            conn.execute("""INSERT INTO review_checks(job_id,position,requirement,kind,answer)
                VALUES (?,2,?,'required','skip')""", (key, "Experience with statistical modeling."))
    return folder, [*args[:-1], "qlora"], name, opts


def test_private_training_requests_and_comparisons(annotated, monkeypatch, capsys):
    folder, cli, name, opts = annotated
    assert main([*cli, "prepare", name, *opts]) == 0
    request = xp.read(folder/"qlora-dev.json")
    assert (folder/"qlora-dev.json").stat().st_mode & 0o077 == 0
    assert {r["task"] for r in request["train"]} == {"fit", "work", "support", "evidence"}
    assert {r["task"] for r in request["eval"]} == {"fit", "work", "support", "evidence", "remove", "control"}
    assert all(r["key"][0] in "12" and "label" in r for r in request["train"])
    assert all(r["key"][0] in "345" and "label" not in r for r in request["eval"])
    assert all(s not in str(request) for s in ("never input", "training score", "test.invalid", "agent_fit",
                                             "Fixture", "<|im_end|>", "example-exp-01", "team 6."))
    assert len(xp.load(folder, "train-answers")) == 2
    assert main([*cli, "prepare", name, "--final"]) == 1
    assert not (folder/"qlora-holdout.json").exists()
    assert main([*cli, "prepare", name, "--train-jobs", "1"]) == 0
    assert len(xp.read(folder/"qlora-dev-1.json")["train"]) == 4
    original = xp.load
    def guard(directory, key):
        assert key not in ("dev-labels", "dev-answers", "holdout-labels", "holdout-answers")
        return original(directory, key)
    with monkeypatch.context() as m:
        m.setattr(xp, "load", guard)
        assert qlora.build(folder, "dev", None) == request
    path = folder/"response.json"
    reply = worker(request)
    xp.save(path, reply)
    compare = [*cli, "compare", name, "--results", str(path)]
    assert main(compare) == 0
    data = xp.read(folder/"qlora-dev-report.json")
    assert set(data["methods"]) == {"bm25", "scores", "joint", "nf4"}
    assert data["methods"]["joint"]["fit_8"]["found"] == 2
    assert data["methods"]["joint"]["fit_8"]["extra"] == 1
    assert data["methods"]["nf4"]["support"]["macro_f1"] is None
    assert data["methods"]["scores"]["support"]["links"] == 3
    assert data["joint_minus_nf4_fit_mae"]["delta"] == 0
    assert main([*cli, "report", name]) == 0
    with monkeypatch.context() as m:
        m.setattr(xp, "load", guard)
        assert main([*cli, "prepare", name, "--final"]) == 0
    final = xp.read(folder/"qlora-holdout.json")
    assert not final["train"] and final["lock"] == reply["lock"]
    assert all("label" not in r and r["key"][0] == "6" for r in final["eval"])
    assert main(compare) == 1  # frozen selection
    assert main([*compare, "--final"]) == 1  # development predictions
    changed = worker(deepcopy(final))
    changed["lock"]["settings"]["fixture"] = False
    xp.save(path, changed)
    assert main([*compare, "--final"]) == 1
    xp.save(path, worker(final))
    assert main([*compare, "--final"]) == 0
    assert main([*compare, "--final"]) == 1
    assert main([*cli, "report", name, "--final"]) == 0
    assert "never input" not in str(capsys.readouterr())


def test_compare_includes_paired_local_methods_and_validates_coverage(annotated):
    folder, cli, name, opts = annotated
    assert main([*cli, "prepare", name, *opts]) == 0
    req = xp.read(folder/"qlora-dev.json")
    for method in xp.METHODS:
        predictions = [{"job_id": i, "work": 8, "fit": None if method == "hybrid" and i == 3 else 6}
                       for i in (3, 4, 5)]
        xp.save_predictions(folder, "dev", method, predictions, {})
    report = qlora.compare(folder, "dev", None, worker(req))
    assert len(report["methods"]) == 7
    assert report["paired"] == {"work": 3, "fit": 2}
    assert report["methods"]["hybrid"]["fit_8"]["missed"] == 2
    for invalid in (-1, True, 10, None):
        result = worker(req)
        result["methods"]["joint"][0] = invalid
        with pytest.raises(ValueError, match="Incomplete"):
            qlora.compare(folder, "dev", None, result)
    with pytest.raises(ValueError, match="between"):
        qlora.build(folder, "dev", 10)


def test_counterfactual_link_detects_dependency_and_evidence_errors():
    facts = {"a": "I ran experiments.", "b": "Prepared customer budgets."}
    questions = [{"job_id": 9, "position": i, "quote": "I ran experiments."} for i in (1, 2, 3)]
    answers = [q | {"answer": verdict, "fact": "a" if i == 0 else None}
               for i, (q, verdict) in enumerate(zip(questions, annotations.ANSWERS))]
    output = {"9.1/support": 0, "9.2/support": 1, "9.3/support": 0, "9.1/remove": 2, "9.1/control": 0,
              "9.1/evidence": qlora._order(facts, "9.1").index("a")}
    metric = benchmark.semantic(questions, answers, facts, output)
    assert metric["correct_links"] == 1 and metric["false_support"] == 1
    assert metric["deletion"] == {"n": 1, "support_weakened": 1, "control_changed": 0}
    assert metric["macro_f1"] == pytest.approx(5/9, abs=.0001)


def test_unlinked_judgments_score_support_but_cannot_measure_evidence(annotated, run_data):
    folder, cli, name, opts = annotated
    with connect_db(run_data[0]) as conn:
        conn.execute("UPDATE review_checks SET fact_hash = NULL")
    assert main([*cli, "prepare", name, *opts]) == 0
    request = xp.read(folder / "qlora-dev.json")
    assert {r["task"] for r in request["train"]} == {"work", "fit", "support"}
    assert sum(r["task"] == "evidence" for r in request["eval"]) == 3
    report = qlora.compare(folder, "dev", None, worker(request))
    for method in qlora.WORKERS:
        support = report["methods"][method]["support"]
        assert support["classes"]["supported"]["n"] == report["requirements"] == 3
        assert support["links"] == 0 and support["evidence_accuracy"] is None
        assert support["deletion"] == {"n": 0, "support_weakened": 0, "control_changed": 0}


def test_ranking_only_on_judged_pools_with_competition_and_qualified_jobs():
    cases = [{"review_day": "A", "job_id": i, "work_floor": 8} for i in range(4)]
    labels = [{"fit": 8, "work": n} for n in [8, 7, 6, 5]]
    assert benchmark.ranking(cases, labels, labels, 8)["ndcg_3"] == 1.0
    assert benchmark.ranking(cases, labels, labels[::-1], 8)["ndcg_3"] == 0
    assert benchmark.ranking(cases[:2], labels[:2], labels[:2], 8)["days"] == 0
    assert benchmark.ranking(cases, labels, labels, 9)["ndcg_3"] is None
